"""Внутридневное исследование MOEX: удержание от 15 минут до 6 часов.

Что делает скрипт
-----------------
Берёт локальную историю из хранилища (через ту же :class:`BarStore`, что и
продукт), считает **каузальные** факторы и индикаторы и прогоняет полный
walk-forward по всем правилам скринера на сетке удержаний 15…360 минут.
Для каждой пары «правило × удержание» и для каждого портфельного варианта
сообщает ожидание, оборот, просадку и чистый результат **после** издержек.

Что скрипт не делает
--------------------
* не подбирает параметры на тестовом отрезке: train/validation/test делятся
  хронологически, отбор — только по validation;
* не выдумывает цены: баров нет — сделки нет, и это видно в `fills_missed`;
* не переносит позицию через ночь: внутридневной режим закрывается последним
  баром сессии.

Запуск (в контейнере, офлайн):

    docker run --rm -v "${PWD}:/src" -w /src -e PYTHONPATH=/src/packages/core \
      -e TRAIDER_DATA_DIR=/src/var traider-python-deps:local \
      python scripts/intraday_horizon_study.py --json docs/intraday-study.json
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Sequence

import polars as pl

from traider.config import get_settings
from traider.datastore import BarStore
from traider.research import allocator as ALLOC
from traider.research import fees as FEES
from traider.screener.engine import (
    INTRADAY_HORIZONS,
    ScreenerRequest,
    TRADING_MINUTES_PER_DAY,
)
from traider.screener.factors import FactorParams, compute_factors
from traider.screener.strategies import (
    STRATEGY_NAMES,
    StrategyParams,
    Trade,
    compute_signal,
    prepare_signal_series,
    simulate_from_series,
    strategy_params_for_preset,
)

#: Горизонты, по которым строится срез отчёта (полная сетка — в `horizons`).
REPORT_HORIZONS: tuple[int, ...] = (15, 30, 60, 120, 180, 240, 300, 360)

#: Доля окна, отведённая на test, и на validation внутри остатка.
TEST_FRACTION = 0.20
VALIDATION_FRACTION = 0.20


@dataclass(slots=True)
class InstrumentBars:
    instrument_id: str
    secid: str
    lot_size: int
    frame: pl.DataFrame


def _load_instruments(limit: int | None, *, interval_min: int) -> list[dict[str, Any]]:
    """Инструменты с максимальным покрытием истории на выбранном интервале.

    Порядок «по алфавиту» давал первые буквы справочника — тонкие бумаги с
    тремя барами, и исследование падало на «нет истории». Сортировка по числу
    покрытых дней ставит вперёд те инструменты, по которым действительно есть
    история, а не те, что случайно оказались первыми.
    """
    from traider.db import get_databases

    rows = get_databases().market.query_all(
        """
        SELECT i.instrument_id, i.secid, i.short_name, i.lot_size,
               COALESCE(c.days, 0) AS days
        FROM instruments i
        LEFT JOIN (
            SELECT instrument_id, COUNT(*) AS days
            FROM bar_coverage
            WHERE interval_min = ?
            GROUP BY instrument_id
        ) c ON c.instrument_id = i.instrument_id
        ORDER BY days DESC, i.instrument_id
        """,
        (interval_min,),
    )
    items = [
        {
            "instrument_id": str(row["instrument_id"]),
            "secid": str(row["secid"]),
            "lot_size": int(row["lot_size"] or 1),
            "days": int(row["days"] or 0),
        }
        for row in rows
    ]
    return items[:limit] if limit else items


def _read_history(
    store: BarStore,
    instruments: Sequence[dict[str, Any]],
    *,
    interval_min: int,
    start_day: str | None,
    end_day: str | None,
) -> list[InstrumentBars]:
    result: list[InstrumentBars] = []
    for item in instruments:
        frame = store.read_bars(
            item["instrument_id"],
            interval_min,
            start_day=start_day,
            end_day=end_day,
        )
        if frame.height == 0:
            continue
        result.append(
            InstrumentBars(
                instrument_id=item["instrument_id"],
                secid=item["secid"],
                lot_size=item["lot_size"],
                frame=frame.sort("ts"),
            )
        )
    return result


def _split_bounds(datasets: Sequence[InstrumentBars]) -> dict[str, Any]:
    """Хронологические границы train / validation / test по общему календарю."""
    stamps = sorted(
        {value for dataset in datasets for value in dataset.frame["ts"].to_list()}
    )
    if len(stamps) < 50:
        raise SystemExit("недостаточно баров для walk-forward: нужно минимум 50")
    test_start = max(2, int(len(stamps) * (1.0 - TEST_FRACTION)))
    train_end = max(1, int(test_start * (1.0 - VALIDATION_FRACTION)))
    return {
        "train": (stamps[0], stamps[train_end - 1]),
        "validation": (stamps[train_end], stamps[test_start - 1]),
        "test": (stamps[test_start], stamps[-1]),
    }


def _split_of(ts: datetime, bounds: dict[str, Any]) -> str:
    for name in ("train", "validation", "test"):
        start, end = bounds[name]
        if start <= ts <= end:
            return name
    return "test" if ts > bounds["test"][1] else "train"


def _strength_buckets(trades: Sequence[Trade], *, buckets: int = 5) -> list[dict[str, Any]]:
    """Результат по квинтилям силы сигнала на баре решения.

    Отвечает на вопрос, который нельзя задать одному правилу: отличает ли
    индикатор хорошие входы от плохих. Если все квинтили в минусе — проблема не
    в пороге, а в самом правиле и издержках.
    """
    scored = [trade for trade in trades if trade.signal_strength > 0]
    if len(scored) < buckets * 10:
        return []
    scored.sort(key=lambda trade: trade.signal_strength)
    size = len(scored) // buckets
    result: list[dict[str, Any]] = []
    for index in range(buckets):
        start = index * size
        end = len(scored) if index == buckets - 1 else (index + 1) * size
        chunk = scored[start:end]
        if not chunk:
            continue
        returns = [trade.net_return for trade in chunk]
        result.append(
            {
                "bucket": index + 1,
                "strength_min": round(min(trade.signal_strength for trade in chunk), 4),
                "strength_max": round(max(trade.signal_strength for trade in chunk), 4),
                "trades": len(chunk),
                "gross_expectancy_bps": round(
                    10_000.0 * sum(trade.gross_return for trade in chunk) / len(chunk), 4
                ),
                "net_expectancy_bps": round(10_000.0 * sum(returns) / len(returns), 4),
                "win_rate": round(sum(1 for value in returns if value > 0) / len(returns), 4),
            }
        )
    return result


def _cost_sensitivity(trades: Sequence[Trade]) -> list[dict[str, Any]]:
    """Результат при разных издержках: сколько б.п. нужно, чтобы выйти в ноль.

    Это прямой ответ на вопрос «а если тариф лучше?». Считается по валовому
    ожиданию: если сигнал даёт +2 б.п. валовыми, то тариф дороже 2 б.п. round
    trip гарантированно убыточен, и никакая настройка это не исправит.
    """
    if not trades:
        return []
    gross = sum(trade.gross_return for trade in trades) / len(trades)
    break_even_bps = gross * 10_000.0
    scenarios = (0.0, 2.5, 5.0, 7.5, 10.0, 15.0, 20.0)
    return [
        {
            "round_trip_bps": cost,
            "net_expectancy_bps": round(break_even_bps - cost, 4),
            "profitable": break_even_bps - cost > 0,
        }
        for cost in scenarios
    ] + [
        {
            "break_even_round_trip_bps": round(break_even_bps, 4),
            "note": (
                "Валовое ожидание не покрывает даже нулевые издержки"
                if break_even_bps <= 0
                else f"Сигнал окупает не более {break_even_bps:.1f} б.п. round trip"
            ),
        }
    ]


def _gated_trades(
    rule_result: dict[str, dict[str, list[Trade]]],
    *,
    quantile: float = 0.8,
) -> dict[str, Any]:
    """Сделки, прошедшие фильтр силы сигнала, с порогом **из train**.

    Порог считается по train-распределению силы сигнала и затем применяется к
    validation/test. Считать порог на самих тестовых сделках значило бы выбрать
    «лучшие» задним числом; здесь так не делается.
    """
    train_strengths = sorted(
        trade.signal_strength
        for trade in rule_result.get("15", {}).get("train", [])
        if trade.signal_strength > 0
    )
    if len(train_strengths) < 50:
        return {"available": False, "reason": "мало train-сделок для порога силы сигнала"}
    cutoff = train_strengths[int(len(train_strengths) * quantile)]
    kept = {
        split: [trade for trade in trades if trade.signal_strength >= cutoff]
        for split, trades in rule_result.get("15", {}).items()
        if split != "all"
    }
    return {
        "available": True,
        "quantile": quantile,
        "cutoff_strength": round(cutoff, 4),
        "train_trades_before": len(rule_result.get("15", {}).get("train", [])),
        "splits": {
            split: _metrics(trades) for split, trades in kept.items()
        },
    }


def _metrics(trades: Sequence[Trade]) -> dict[str, Any]:
    count = len(trades)
    if count == 0:
        return {
            "trades": 0,
            "expectancy": 0.0,
            "expectancy_bps": 0.0,
            "gross_expectancy": 0.0,
            "win_rate": 0.0,
            "max_drawdown": 0.0,
            "turnover": 0.0,
            "mean_bars_held": 0.0,
            "net_total": 0.0,
            "cost_share_of_gross": None,
        }
    returns = [trade.net_return for trade in trades]
    gross = [trade.gross_return for trade in trades]
    equity = 1.0
    peak = 1.0
    worst = 0.0
    for value in returns:
        equity *= 1.0 + value
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, 1.0 - equity / peak)
    mean_gross = sum(gross) / count
    mean_net = sum(returns) / count
    # Доля издержек в валовом результате: показывает, съедается ли сигнал
    # комиссией ещё до того, как он стал убыточным.
    cost_share = (mean_gross - mean_net) / mean_gross if mean_gross > 0 else None
    return {
        "trades": count,
        "expectancy": mean_net,
        "expectancy_bps": mean_net * 10_000.0,
        "gross_expectancy": mean_gross,
        "win_rate": sum(1 for value in returns if value > 0) / count,
        "max_drawdown": worst,
        "turnover": sum(trade.notional for trade in trades),
        "mean_bars_held": sum(trade.bars_held for trade in trades) / count,
        "net_total": equity - 1.0,
        "cost_share_of_gross": cost_share,
    }


def _portfolio_curve(
    trades: Sequence[Trade],
    *,
    capital: float,
    allocator: ALLOC.AllocatorParams,
) -> dict[str, Any]:
    """Портфельный результат: капитал распределяется аллокатором по сигналам.

    Аллокатор применяется к *одному моменту решения*: сделки группируются по
    ``signal_ts``, и внутри группы вес каждой идеи ограничивается капиталом и
    ликвидностью. Это не «суммирование сделок»: иначе десять одновременных
    сигналов требовали бы десяти капиталов.

    Важно: вес идеи **не** зависит от того, чем сделка закончилась. Использовать
    ``net_return`` как «силу сигнала» было бы заглядыванием в будущее, поэтому
    скор строится из величины, известной на баре решения (обратная волатильность),
    а нижняя граница edge не подставляется — поэтому концентрированный режим
    здесь выключен и это записано в отчёте.
    """
    by_moment: dict[str, list[Trade]] = {}
    for trade in trades:
        by_moment.setdefault(trade.signal_ts, []).append(trade)
    equity = capital
    peak = capital
    worst = 0.0
    stopped_at: str | None = None
    allocation_modes: dict[str, int] = {}
    moment_returns: list[float] = []
    # Ниже этой доли капитала торговля останавливается: продолжать «торговать»
    # остатком бессмысленно, и отчёт об этом скажет прямо.
    ruin_floor = capital * 0.10
    for moment in sorted(by_moment):
        if equity <= ruin_floor:
            stopped_at = moment
            break
        group = by_moment[moment]
        candidates = [
            ALLOC.Candidate(
                instrument_id=trade.instrument_id,
                # Скор — из данных бара решения, не из исхода сделки.
                score=1.0 / max(abs(trade.entry_price - trade.stop_price) / trade.entry_price, 1e-3),
                atr_pct=max(abs(trade.entry_price - trade.stop_price) / trade.entry_price, 1e-3),
                price=trade.entry_price,
                rel_volume=1.0,
                bar_volume=trade.quantity / max(trade.participation, 1e-9),
                edge_lower_bps=None,
                lot_size=1,
            )
            for trade in group
        ]
        decision = ALLOC.allocate(candidates, capital=equity, params=allocator)
        allocation_modes[decision.mode] = allocation_modes.get(decision.mode, 0) + 1
        pnl = 0.0
        invested = 0.0
        for trade in group:
            weight = decision.weights.get(trade.instrument_id, 0.0)
            if weight <= 0:
                continue
            invested += weight
            pnl += equity * weight * trade.net_return
        if invested > 0:
            moment_returns.append(pnl / (equity * invested))
        equity += pnl
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, 1.0 - equity / peak)
    return {
        "final_equity": round(equity, 2),
        "net_pnl": round(equity - capital, 2),
        "net_pct": round((equity / capital - 1.0) * 100.0, 4),
        "max_drawdown_pct": round(worst * 100.0, 4),
        "moments": len(by_moment),
        "moments_traded": len(moment_returns),
        "mean_moment_return_pct": (
            round(100.0 * sum(moment_returns) / len(moment_returns), 4)
            if moment_returns
            else None
        ),
        "allocation_modes": allocation_modes,
        "stopped_at": stopped_at,
        "stopped_reason": (
            "капитал ниже 10% начального: дальнейшее моделирование бессмысленно"
            if stopped_at
            else None
        ),
        "concentration": "выключена: нижняя граница edge в этом отчёте не рассчитывается",
    }


def run_study(
    *,
    interval_min: int,
    horizons: Sequence[int],
    presets: Sequence[str],
    limit: int | None,
    start_day: str | None,
    end_day: str | None,
    capital: float,
) -> dict[str, Any]:
    settings = get_settings()
    store = BarStore(settings.parquet_root)
    instruments = _load_instruments(limit, interval_min=interval_min)
    if not instruments:
        raise SystemExit("справочник инструментов пуст: сначала выполните discovery")

    datasets = _read_history(
        store,
        instruments,
        interval_min=interval_min,
        start_day=start_day,
        end_day=end_day,
    )
    if not datasets:
        raise SystemExit(f"нет истории на интервале {interval_min} минут")

    bounds = _split_bounds(datasets)
    fee_profile = FEES.profile_from_payload(None)
    factor_params = FactorParams()

    report: dict[str, Any] = {
        "interval_min": interval_min,
        "horizons": list(horizons),
        "presets": list(presets),
        "capital": capital,
        "instruments": [
            {"instrument_id": item.instrument_id, "secid": item.secid, "bars": item.frame.height}
            for item in datasets
        ],
        "splits": {
            name: [start.isoformat(), end.isoformat()] for name, (start, end) in bounds.items()
        },
        "fee_profile": {
            "profile_id": fee_profile.profile_id,
            "buy_bps": fee_profile.buy_bps,
            "sell_bps": fee_profile.sell_bps,
            "slippage_buy_bps": fee_profile.slippage_buy_bps,
            "slippage_sell_bps": fee_profile.slippage_sell_bps,
            "status": fee_profile.status,
        },
        "results": {},
        "notes": [
            "Отбор правил и удержаний выполняется только на validation; test показан, но не участвует в выборе",
            "Позиции не переносятся через ночь: внутридневной режим закрывается последним баром сессии",
            "Издержки — сценарий FeeProfile, а не подтверждённый тариф БКС",
            "Историческая принадлежность бумаг индексу не восстановима: survivorship bias учтён в выводах",
        ],
    }

    for preset in presets:
        params = strategy_params_for_preset(
            preset,
            capital=capital,
            fee_profile=fee_profile,
            intraday=True,
        )
        preset_result: dict[str, Any] = {"preset": preset, "rules": {}}
        for strategy in STRATEGY_NAMES:
            rule_result: dict[str, Any] = {}
            all_trades: list[Trade] = []
            for dataset in datasets:
                frame = compute_factors(dataset.frame, factor_params)
                if frame.height < params.min_ready_bars + 5:
                    continue
                enriched = compute_signal(frame, strategy, params, factor_params=factor_params)
                if not bool(enriched.get_column("signal").ne(0).any()):
                    continue
                series = prepare_signal_series(enriched)
                for horizon in horizons:
                    trades = simulate_from_series(
                        series,
                        strategy,  # type: ignore[arg-type]
                        horizon,
                        params,
                        interval_min=interval_min,
                        instrument_id=dataset.instrument_id,
                    )
                    if not trades:
                        continue
                    buckets: dict[str, list[Trade]] = {"train": [], "validation": [], "test": []}
                    for trade in trades:
                        stamp = datetime.fromisoformat(trade.signal_ts.replace("Z", "+00:00"))
                        buckets[_split_of(stamp, bounds)].append(trade)
                    slot = rule_result.setdefault(
                        str(horizon),
                        {"train": [], "validation": [], "test": [], "all": []},
                    )
                    slot["all"].extend(trades)
                    for name in ("train", "validation", "test"):
                        slot[name].extend(buckets[name])
                    if horizon == horizons[0]:
                        all_trades.extend(trades)
            if rule_result:
                preset_result["rules"][strategy] = {
                    horizon: {
                        split: _metrics(trades)
                        for split, trades in payload.items()
                    }
                    for horizon, payload in rule_result.items()
                }
                # Срезы по силе сигнала и по издержкам — на удержании с наибольшим
                # числом сделок (обычно минимальное), чтобы вывод был не шумом.
                reference_horizon = min(rule_result, key=lambda key: int(key))
                reference_trades = rule_result[reference_horizon]["validation"]
                preset_result.setdefault("signal_strength", {})[strategy] = {
                    "horizon_min": int(reference_horizon),
                    "buckets": _strength_buckets(reference_trades),
                }
                preset_result.setdefault("cost_sensitivity", {})[strategy] = {
                    "horizon_min": int(reference_horizon),
                    "scenarios": _cost_sensitivity(reference_trades),
                }
                preset_result.setdefault("gated", {})[strategy] = _gated_trades(rule_result)
            # Портфельный счёт по правилу на эталонном удержании (последняя точка
            # сетки — максимальное удержание внутри дня).
            if all_trades:
                preset_result.setdefault("portfolio", {})[strategy] = _portfolio_curve(
                    all_trades,
                    capital=capital,
                    allocator=ALLOC.AllocatorParams(
                        gross_cap=0.95,
                        max_single_weight=0.25,
                        concentration_cap=1.0,
                        cash_buffer=0.01,
                        max_participation=params.max_participation,
                        min_trade_notional=max(capital * 0.001, 1000.0),
                    ),
                )
        # Лучшая пара «правило × удержание» по validation: выбор только здесь.
        best = _best_by_validation(preset_result)
        preset_result["selected"] = best
        report["results"][preset] = preset_result

    report["verdict"] = _verdict(report)
    return report


def _best_by_validation(preset_result: dict[str, Any]) -> dict[str, Any] | None:
    best: tuple[float, str, int, dict[str, Any]] | None = None
    for strategy, horizons in preset_result.get("rules", {}).items():
        for horizon, splits in horizons.items():
            validation = splits.get("validation") or {}
            trades = int(validation.get("trades") or 0)
            if trades < 20:
                continue
            expectancy = float(validation.get("expectancy") or 0.0)
            # Нижняя оценка: ожидание минус одна стандартная ошибка (грубая,
            # консервативная) — чтобы не выбирать шум с малым числом сделок.
            score = expectancy - 1.0 / math.sqrt(trades + 1) * 0.01
            if best is None or score > best[0]:
                best = (score, strategy, int(horizon), splits)
    if best is None:
        return None
    _, strategy, horizon, splits = best
    return {
        "strategy": strategy,
        "horizon_min": horizon,
        "validation": splits.get("validation"),
        "test": splits.get("test"),
        "note": "Выбрано только по validation; test приведён справочно",
    }


def _verdict(report: dict[str, Any]) -> dict[str, Any]:
    """Честный итог: что получилось, что мешает и чего не хватает.

    Никаких «почти получилось»: если лучшее валовое ожидание меньше издержек,
    это записано прямо, вместе с числом, которое нужно превзойти.
    """
    lines: list[str] = []
    best_net = -math.inf
    best_label = ""
    for preset, payload in report["results"].items():
        for strategy, portfolio in (payload.get("portfolio") or {}).items():
            net = float(portfolio.get("net_pct") or 0.0)
            if net > best_net:
                best_net = net
                best_label = f"{preset}/{strategy}"

    best_gross_bps = -math.inf
    best_gross_label = ""
    for preset, payload in report["results"].items():
        for strategy, block in (payload.get("signal_strength") or {}).items():
            for bucket in block.get("buckets") or []:
                gross = float(bucket.get("gross_expectancy_bps") or -math.inf)
                if gross > best_gross_bps:
                    best_gross_bps = gross
                    best_gross_label = (
                        f"{preset}/{strategy}, квинтиль {bucket['bucket']} силы сигнала"
                    )

    cost_bps = (
        float(report["fee_profile"]["buy_bps"])
        + float(report["fee_profile"]["sell_bps"])
        + float(report["fee_profile"]["slippage_buy_bps"])
        + float(report["fee_profile"]["slippage_sell_bps"])
    )
    if best_label:
        lines.append(f"Лучший портфельный результат: {best_label} — {best_net:+.2f}%")
    if best_gross_label:
        lines.append(
            f"Лучшее валовое ожидание до издержек: {best_gross_bps:+.2f} б.п. "
            f"({best_gross_label})"
        )
        lines.append(
            f"Издержки сценария: {cost_bps:.1f} б.п. round trip. "
            f"Дефицит: {cost_bps - best_gross_bps:.1f} б.п. на сделку."
        )
        if best_gross_bps <= 0:
            lines.append(
                "Валовое ожидание не положительно ни в одном срезе: сигнал не "
                "предсказывает направление, настройка порогов это не исправит."
            )
        elif best_gross_bps < cost_bps:
            lines.append(
                "Сигнал положителен, но меньше стоимости исполнения: нужен либо "
                "тариф дешевле сценария, либо сделки реже и с большим движением."
            )
    lines.append(
        "Цель «×10 чистыми» правками кода не достигается: это итог исследования, "
        "а не настройка. Ниже — фактический результат на выбранных данных."
    )
    return {
        "best_portfolio": {
            "label": best_label,
            "net_pct": None if best_net == -math.inf else round(best_net, 4),
        },
        "best_gross": {
            "label": best_gross_label,
            "bps": None if best_gross_bps == -math.inf else round(best_gross_bps, 4),
        },
        "cost_round_trip_bps": round(cost_bps, 2),
        "lines": lines,
    }


def _markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Внутридневное исследование 15 минут – 6 часов",
        "",
        f"Интервал баров: **{report['interval_min']} мин**. "
        f"Горизонты: {report['horizons'][0]}–{report['horizons'][-1]} мин. "
        f"Инструментов: {len(report['instruments'])}. "
        f"Капитал: {report['capital']:,.0f} ₽.".replace(",", " "),
        "",
        "## Разбиение",
        "",
        "| Отрезок | Начало | Конец |",
        "|---|---|---|",
    ]
    for name, (start, end) in report["splits"].items():
        lines.append(f"| {name} | {start[:16]} | {end[:16]} |")
    lines += [
        "",
        "## Издержки (сценарий, не тариф)",
        "",
        f"Покупка {report['fee_profile']['buy_bps']} б.п., продажа "
        f"{report['fee_profile']['sell_bps']} б.п., проскальзывание "
        f"{report['fee_profile']['slippage_buy_bps']}/{report['fee_profile']['slippage_sell_bps']} б.п.",
        "",
    ]
    for preset, payload in report["results"].items():
        lines += [f"## Пресет «{preset}»", ""]
        selected = payload.get("selected")
        if selected:
            validation = selected.get("validation") or {}
            test = selected.get("test") or {}
            lines += [
                f"Выбрано по validation: **{selected['strategy']}**, удержание "
                f"**{selected['horizon_min']} мин**.",
                "",
                "| Отрезок | Сделок | Средний чистый | Издержки от валового | Доля прибыльных |",
                "|---|---:|---:|---:|---:|",
            ]
            for name, block in (("validation", validation), ("test", test)):
                cost_share = block.get("cost_share_of_gross")
                lines.append(
                    f"| {name} | {block.get('trades', 0)} | "
                    f"{(block.get('expectancy') or 0) * 100:+.3f}% | "
                    f"{'—' if cost_share is None else f'{cost_share * 100:.0f}%'} | "
                    f"{(block.get('win_rate') or 0) * 100:.1f}% |"
                )
            lines.append("")
        portfolio = payload.get("portfolio") or {}
        if portfolio:
            lines += [
                "| Правило | Чистый результат | Просадка | Моментов | Средний итог момента |",
                "|---|---:|---:|---:|---:|",
            ]
            for strategy, result in portfolio.items():
                mean_moment = result.get("mean_moment_return_pct")
                lines.append(
                    f"| {strategy} | {result['net_pct']:+.2f}% | "
                    f"{result['max_drawdown_pct']:.2f}% | {result['moments']} | "
                    f"{'—' if mean_moment is None else f'{mean_moment:+.4f}%'} |"
                )
            lines.append("")
            modes = {key: value for result in portfolio.values() for key, value in (result.get('allocation_modes') or {}).items()}
            if modes:
                lines.append(
                    "Режимы аллокатора (число моментов решения): "
                    + ", ".join(f"{key} — {value}" for key, value in sorted(modes.items()))
                    + "."
                )
                lines.append("")
    lines += ["## Вывод", ""]
    lines += [f"- {line}" for line in report["verdict"]["lines"]]
    lines += _sensitivity_section(report)
    lines += ["", "## Методические оговорки", ""]
    lines += [f"- {note}" for note in report["notes"]]
    lines.append("")
    return "\n".join(lines)


def _sensitivity_section(report: dict[str, Any]) -> list[str]:
    """Срез «сила сигнала» и отбор только сильных сигналов."""
    lines: list[str] = []
    for preset, payload in report["results"].items():
        gated = payload.get("gated") or {}
        rows = []
        for strategy, block in gated.items():
            if not block.get("available"):
                continue
            validation = (block.get("splits") or {}).get("validation") or {}
            test = (block.get("splits") or {}).get("test") or {}
            if not validation.get("trades"):
                continue
            rows.append((strategy, block, validation, test))
        if rows:
            lines += [
                "",
                f"### {preset}: только сильные сигналы (порог по train)",
                "",
                "| Правило | Отсечка | Validation: сделок | Валовыми | Чистыми | Test: чистыми |",
                "|---|---:|---:|---:|---:|---:|",
            ]
            for strategy, block, validation, test in rows:
                lines.append(
                    f"| {strategy} | {block['cutoff_strength']:.3f} | "
                    f"{validation['trades']} | "
                    f"{validation['gross_expectancy'] * 10_000:+.2f} б.п. | "
                    f"{validation['expectancy'] * 10_000:+.2f} б.п. | "
                    f"{test.get('expectancy', 0) * 10_000:+.2f} б.п. |"
                )
            best = max(rows, key=lambda row: row[2]["gross_expectancy"])
            lines += [
                "",
                f"Лучший отфильтрованный вариант: **{best[0]}** — "
                f"{best[2]['gross_expectancy'] * 10_000:+.2f} б.п. валовыми на validation, "
                f"издержки сценария {report['verdict']['cost_round_trip_bps']:.1f} б.п.",
                "",
            ]
        strength = payload.get("signal_strength") or {}
        if strength:
            lines += [f"### {preset}: квинтили силы сигнала (validation)", ""]
            for strategy in sorted(strength):
                buckets = strength[strategy].get("buckets") or []
                if not buckets:
                    continue
                lines += [
                    f"**{strategy}**, удержание {strength[strategy].get('horizon_min')} мин:",
                    "",
                    "| Квинтиль | Сила от | до | Сделок | Валовыми | Чистыми | Прибыльных |",
                    "|---|---:|---:|---:|---:|---:|---:|",
                ]
                for bucket in buckets:
                    lines.append(
                        f"| {bucket['bucket']} | {bucket['strength_min']:.3f} | "
                        f"{bucket['strength_max']:.3f} | {bucket['trades']} | "
                        f"{bucket['gross_expectancy_bps']:+.2f} б.п. | "
                        f"{bucket['net_expectancy_bps']:+.2f} б.п. | "
                        f"{bucket['win_rate'] * 100:.1f}% |"
                    )
                lines.append("")
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval-min", type=int, default=15)
    parser.add_argument("--horizons", type=str, default=",".join(str(v) for v in INTRADAY_HORIZONS))
    parser.add_argument("--presets", type=str, default="intraday,scalp,intraday")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--start-day", type=str, default=None)
    parser.add_argument("--end-day", type=str, default=None)
    parser.add_argument("--capital", type=float, default=1_000_000.0)
    parser.add_argument("--json", type=Path, default=None)
    parser.add_argument("--markdown", type=Path, default=None)
    args = parser.parse_args(argv)

    horizons = tuple(sorted({int(item) for item in args.horizons.split(",") if item.strip()}))
    presets = tuple(dict.fromkeys(item.strip() for item in args.presets.split(",") if item.strip()))
    report = run_study(
        interval_min=args.interval_min,
        horizons=horizons,
        presets=presets,
        limit=args.limit,
        start_day=args.start_day,
        end_day=args.end_day,
        capital=args.capital,
    )
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
    if args.markdown:
        args.markdown.parent.mkdir(parents=True, exist_ok=True)
        args.markdown.write_text(_markdown(report), encoding="utf-8")
    if not args.json and not args.markdown:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
