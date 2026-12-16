"""Dump the project source code plus real training metrics into one text file.

Run in Docker (recommended, same as the other project checks)::

    docker run --rm --network=none \
        -v "${PWD}:/src" -v traider-pro_traider-data:/data:ro -w /src \
        traider-python-deps:local python scripts/dump_project_code.py \
        project-code.txt --data-dir /data

What goes into the file:

* **training metrics** — experiments (supervised and RL), models and their
  artifacts, dataset facts and screener runs, read read-only from the SQLite
  databases. These are the numbers the backend actually persisted; nothing is
  recomputed or invented here;
* **source code** — source, templates, styles, configuration, documentation and
  SQL, skipping generated or binary data (``.git``, ``node_modules``, ``dist``,
  ``var``, caches, lockfiles, images, parquet).

Metrics are optional: ``--no-metrics`` produces a code-only dump, and a missing
database directory is reported in the header instead of failing the run.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = "project-code.txt"
DEFAULT_DATA_DIR = Path("var")

SKIP_DIRS = {
    ".git",
    ".idea",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".ui-review",
    ".venv",
    ".vscode",
    "__pycache__",
    "coverage",
    "dist",
    "htmlcov",
    "node_modules",
    "var",
}

INCLUDE_SUFFIXES = {
    ".css",
    ".html",
    ".ini",
    ".js",
    ".json",
    ".md",
    ".mjs",
    ".ps1",
    ".py",
    ".scss",
    ".sh",
    ".sql",
    ".toml",
    ".ts",
    ".vue",
    ".yaml",
    ".yml",
}

INCLUDE_NAMES = {
    ".dockerignore",
    ".env.example",
    ".gitignore",
    "Makefile",
}

SKIP_NAMES = {
    "package-lock.json",
    "uv.lock",
    "project-code.txt",
}

#: Tables read for the metrics section, in the order they are reported.
DB_FILES = {
    "models": "models.sqlite3",
    "jobs": "jobs.sqlite3",
    "market": "market.sqlite3",
    "oms": "oms.sqlite3",
}


# ---------------------------------------------------------------------------
# Source files
# ---------------------------------------------------------------------------


def should_include(path: Path, output: Path) -> bool:
    if path.resolve() == output:
        return False
    name = path.name
    if name in SKIP_NAMES or name.endswith(".pyc"):
        return False
    if name.startswith("Dockerfile") or name in INCLUDE_NAMES:
        return True
    return path.suffix.lower() in INCLUDE_SUFFIXES


def collect_files(output: Path) -> list[Path]:
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in SKIP_DIRS and not name.startswith(".git")
        )
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if should_include(path, output):
                files.append(path)
    return files


# ---------------------------------------------------------------------------
# Repository facts
# ---------------------------------------------------------------------------


def git_commit() -> str:
    """Current commit without spawning git (the mount may be read-only)."""
    head = ROOT / ".git" / "HEAD"
    if not head.exists():
        return "нет данных"
    text = head.read_text(encoding="utf-8", errors="replace").strip()
    if not text.startswith("ref: "):
        return text[:12]
    ref = ROOT / ".git" / text[5:].strip()
    if ref.exists():
        return ref.read_text(encoding="utf-8", errors="replace").strip()[:12]
    packed = ROOT / ".git" / "packed-refs"
    if packed.exists():
        target = text[5:].strip()
        for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.endswith(target):
                return line.split()[0][:12]
    return "нет данных"


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


def _connect(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    try:
        connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    connection.row_factory = sqlite3.Row
    return connection


def _rows(connection: sqlite3.Connection | None, sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
    if connection is None:
        return []
    try:
        return list(connection.execute(sql, params).fetchall())
    except sqlite3.Error:
        return []


def _json(raw: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return {}


def _pct(value: Any, digits: int = 4) -> str:
    try:
        return f"{float(value) * 100:.{digits}f} %"
    except (TypeError, ValueError):
        return "—"


def _spread(value: Any, digits: int = 4) -> str:
    """Standard deviation, shown as ``±x %`` only when the value is real."""
    try:
        return f"±{float(value) * 100:.{digits}f} %"
    except (TypeError, ValueError):
        return "—"


def _num(value: Any, digits: int = 4) -> str:
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "—"


def _money_text(value: Any) -> str:
    if isinstance(value, str) and value:
        return value
    if value is None:
        return "—"
    return str(value)


def _dataset_section(models: sqlite3.Connection | None) -> list[str]:
    rows = _rows(
        models,
        """
        SELECT manifest_id, name, interval_min, bar_count, instruments,
               content_hash, coverage, created_at
          FROM dataset_manifests
         ORDER BY created_at DESC
         LIMIT 20
        """,
    )
    lines = ["## Наборы данных", ""]
    if not rows:
        lines.append("Наборы данных не найдены.")
        lines.append("")
        return lines
    lines.append("| Набор | Интервал | Баров | Инструментов | Покрытие | Создан |")
    lines.append("|---|---|---|---|---|---|")
    for row in rows:
        instruments = _json(row["instruments"])
        count = len(instruments) if isinstance(instruments, list) else "—"
        coverage = _json(row["coverage"])
        ratio = coverage.get("ratio") if isinstance(coverage, dict) else None
        lines.append(
            "| {name} | {interval} мин | {bars} | {count} | {cov} | {created} |".format(
                name=str(row["name"] or row["manifest_id"])[:40],
                interval=row["interval_min"],
                bars=row["bar_count"],
                count=count,
                cov=_pct(ratio, 2) if ratio is not None else "—",
                created=str(row["created_at"] or "")[:19],
            )
        )
    lines.append("")
    return lines


def _experiment_section(models: sqlite3.Connection | None) -> list[str]:
    rows = _rows(
        models,
        """
        SELECT experiment_id, job_id, dataset, algorithm, status, metrics, config,
               created_at, finished_at, error
          FROM experiments
         ORDER BY created_at DESC
         LIMIT 50
        """,
    )
    lines = ["## Обучение: эксперименты", ""]
    if not rows:
        lines.append("Эксперименты не найдены.")
        lines.append("")
        return lines

    summary_rows: list[str] = []
    detail: list[str] = []
    summary_rows.append(
        "| Эксперимент | Алгоритм | Статус | Фолдов | CV net PnL | Разброс | Худшая просадка | "
        "Test net PnL | Test просадка | Сделок | Артефакт |"
    )
    summary_rows.append("|---|---|---|---|---|---|---|---|---|---|---|")

    for row in rows:
        metrics = _json(row["metrics"])
        config = _json(row["config"])
        cv = metrics.get("cv") or {}
        test = metrics.get("test") or {}
        test_metrics = (test.get("metrics") or {}) if isinstance(test, dict) else {}
        algorithm = str(row["algorithm"] or "")
        if row["status"] != "succeeded":
            artifact = "—"
        elif algorithm in {"PPO", "SAC", "TD3"}:
            artifact = "RL .zip"
        else:
            artifact = "JSON-чекпойнт"
        summary_rows.append(
            "| {eid} | {algo} | {status} | {folds} | {cv} | {std} | {dd} | {test} | {tdd} | "
            "{trades} | {artifact} |".format(
                eid=str(row["experiment_id"])[:18],
                algo=algorithm or "—",
                status=row["status"],
                folds=cv.get("fold_count", "—"),
                cv=_pct(cv.get("net_pnl_pct_mean")),
                std=_spread(cv.get("net_pnl_pct_std")),
                dd=_pct(cv.get("max_drawdown_worst", cv.get("max_drawdown"))),
                test=_pct(test_metrics.get("net_pnl_pct")),
                tdd=_pct(test_metrics.get("max_drawdown")),
                trades=test_metrics.get("trade_count", cv.get("trade_count_mean", "—")),
                artifact=artifact,
            )
        )

        lines_detail: list[str] = []
        lines_detail.append(f"### {row['experiment_id']} — {algorithm}")
        lines_detail.append("")
        lines_detail.append(f"- Статус: {row['status']}")
        lines_detail.append(f"- Набор: {row['dataset']}")
        lines_detail.append(f"- Задача: {row['job_id'] or '—'}")
        lines_detail.append(f"- Создан: {row['created_at']}")
        lines_detail.append(f"- Завершён: {row['finished_at'] or '—'}")
        if row["error"]:
            lines_detail.append(f"- Ошибка: {str(row['error'])[:400]}")
        folds = config.get("folds") if isinstance(config, dict) else None
        execution = config.get("execution") if isinstance(config, dict) else None
        rl = config.get("rl") if isinstance(config, dict) else None
        if folds:
            lines_detail.append(
                "- Фолды: {n}, горизонт {h} баров, test {t}".format(
                    n=folds.get("n_folds"),
                    h=folds.get("horizon_bars"),
                    t=folds.get("test_fraction"),
                )
            )
        if execution:
            lines_detail.append(
                "- Исполнение: комиссия {c} б.п., проскальзывание {s} б.п., "
                "участие {p}, задержка {l} шаг(ов)".format(
                    c=execution.get("commission_bps"),
                    s=execution.get("slippage_bps"),
                    p=execution.get("max_participation"),
                    l=execution.get("latency_steps", "—"),
                )
            )
        if rl:
            lines_detail.append(
                "- RL: {steps} шагов, seeds {seeds}, params {params}".format(
                    steps=rl.get("total_timesteps"),
                    seeds=rl.get("seeds"),
                    params=json.dumps(rl.get("params") or {}, ensure_ascii=False),
                )
            )
        lines_detail.append("")
        lines_detail.append("**Кросс-валидация (walk-forward)**")
        lines_detail.append("")
        lines_detail.append(
            "- net PnL: {v} (std {s})".format(
                v=_pct(cv.get("net_pnl_pct_mean")), s=_pct(cv.get("net_pnl_pct_std"))
            )
        )
        lines_detail.append(
            "- худшая просадка: {v}".format(
                v=_pct(cv.get("max_drawdown_worst", cv.get("max_drawdown")))
            )
        )
        lines_detail.append(
            "- оборот: {v}, сделок: {t}".format(
                v=_num(cv.get("turnover_mean"), 2), t=_num(cv.get("trade_count_mean"), 1)
            )
        )
        fold_rows = cv.get("folds") or []
        if fold_rows:
            lines_detail.append("")
            lines_detail.append("| Фолд | Seed | net PnL | Просадка | Оборот | Сделок | Тренировка | Проверка |")
            lines_detail.append("|---|---|---|---|---|---|---|---|")
            for fold in fold_rows:
                fold_metrics = fold.get("metrics") or {}
                lines_detail.append(
                    "| {fold} | {seed} | {pnl} | {dd} | {turn} | {trades} | {n_train} | {n_val} |".format(
                        fold=fold.get("fold", "—"),
                        seed=fold.get("seed", "—"),
                        pnl=_pct(fold_metrics.get("net_pnl_pct")),
                        dd=_pct(fold_metrics.get("max_drawdown")),
                        turn=_num(fold_metrics.get("turnover"), 2),
                        trades=fold_metrics.get("trade_count", "—"),
                        n_train=fold_metrics.get("n_train", "—"),
                        n_val=fold_metrics.get("n_validation", "—"),
                    )
                )
        if test_metrics:
            lines_detail.append("")
            lines_detail.append("**Отложенная выборка (один раз)**")
            lines_detail.append("")
            lines_detail.append(
                "- капитал: {init} → {final}, net PnL {pnl} ({pct})".format(
                    init=_money_text(test_metrics.get("initial_cash")),
                    final=_money_text(test_metrics.get("final_equity")),
                    pnl=_money_text(test_metrics.get("net_pnl")),
                    pct=_pct(test_metrics.get("net_pnl_pct")),
                )
            )
            lines_detail.append(
                "- просадка {dd}, оборот {turn}, сделок {trades}, комиссии {fees}".format(
                    dd=_pct(test_metrics.get("max_drawdown")),
                    turn=_num(test_metrics.get("turnover"), 2),
                    trades=test_metrics.get("trade_count", "—"),
                    fees=_money_text(test_metrics.get("fees_paid")),
                )
            )
            lines_detail.append(
                "- реализованный PnL {r}, нереализованный {u}, шагов {s}, частичных fills {p}".format(
                    r=_money_text(test_metrics.get("realized_pnl")),
                    u=_money_text(test_metrics.get("unrealized_pnl")),
                    s=test_metrics.get("steps", "—"),
                    p=test_metrics.get("partial_fills", "—"),
                )
            )
        benchmarks = (test.get("benchmarks") if isinstance(test, dict) else None) or metrics.get(
            "benchmarks"
        )
        if benchmarks:
            lines_detail.append("")
            lines_detail.append("**Ориентиры на том же окне**")
            lines_detail.append("")
            lines_detail.append("| Ориентир | net PnL | Просадка | Сделок |")
            lines_detail.append("|---|---|---|---|")
            for name in ("cash", "equal", "momentum"):
                item = benchmarks.get(name) if isinstance(benchmarks, dict) else None
                if not item:
                    continue
                lines_detail.append(
                    "| {name} | {pnl} | {dd} | {trades} |".format(
                        name=name,
                        pnl=_pct(item.get("net_pnl_pct")),
                        dd=_pct(item.get("max_drawdown")),
                        trades=item.get("trade_count", "—"),
                    )
                )
        warnings = metrics.get("warnings") or []
        if warnings:
            lines_detail.append("")
            lines_detail.append("**Предупреждения**")
            lines_detail.append("")
            for warning in warnings:
                lines_detail.append(f"- {warning}")
        lines_detail.append("")
        detail.extend(lines_detail)

    lines.extend(summary_rows)
    lines.append("")
    lines.extend(detail)
    return lines


def _model_section(models: sqlite3.Connection | None) -> list[str]:
    rows = _rows(
        models,
        """
        SELECT model_id, name, algorithm, dataset, status, checkpoint_kind,
               checkpoint, created_at
          FROM models
         ORDER BY created_at DESC
         LIMIT 30
        """,
    )
    lines = ["## Модели и артефакты", ""]
    if not rows:
        lines.append("Модели не найдены.")
        lines.append("")
        return lines
    lines.append("| Модель | Алгоритм | Статус | Чекпойнт | Загружается | SHA-256 | Размер | Создана |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for row in rows:
        checkpoint = _json(row["checkpoint"])
        load_check = checkpoint.get("load_check") if isinstance(checkpoint, dict) else None
        loaded = (
            "да"
            if isinstance(load_check, dict) and load_check.get("loaded") is True
            else "—"
        )
        checksum = str(checkpoint.get("checksum") or "")[:12] if isinstance(checkpoint, dict) else ""
        size = checkpoint.get("bytes") if isinstance(checkpoint, dict) else None
        lines.append(
            "| {mid} | {algo} | {status} | {kind} | {loaded} | {sha} | {size} | {created} |".format(
                mid=str(row["model_id"])[:18],
                algo=row["algorithm"],
                status=row["status"],
                kind=row["checkpoint_kind"],
                loaded=loaded,
                sha=checksum or "—",
                size=f"{size} Б" if size else "—",
                created=str(row["created_at"] or "")[:19],
            )
        )
    lines.append("")
    return lines


def _screener_section(models: sqlite3.Connection | None) -> list[str]:
    rows = _rows(
        models,
        """
        SELECT run_id, status, as_of, preset, horizon_min, interval_min, positions,
               params, results, summary, created_at
          FROM screener_runs
         ORDER BY created_at DESC
         LIMIT 10
        """,
    )
    lines = ["## Скринер: прогоны", ""]
    if not rows:
        lines.append("Прогоны скринера не найдены.")
        lines.append("")
        return lines
    lines.append("| Прогон | Статус | Момент решения | Горизонт | Интервал | Вселенная | Оценено | Время |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for row in rows:
        params = _json(row["params"])
        summary = _json(row["summary"])
        horizon_days = params.get("horizon_days") if isinstance(params, dict) else None
        horizon = f"{horizon_days} дн." if horizon_days else f"{row['horizon_min']} мин"
        timings = summary.get("timings_ms") if isinstance(summary, dict) else None
        total_ms = None
        if isinstance(timings, dict):
            total_ms = timings.get("total_ms")
            if total_ms is None:
                parts = [
                    float(value)
                    for value in timings.values()
                    if isinstance(value, (int, float))
                ]
                total_ms = sum(parts) if parts else None
        lines.append(
            "| {rid} | {status} | {as_of} | {horizon} | {interval} мин | {universe} | "
            "{evaluated} | {time} |".format(
                rid=str(row["run_id"])[:18],
                status=row["status"],
                as_of=str(row["as_of"])[:16],
                horizon=horizon,
                interval=row["interval_min"],
                universe=summary.get("universe_size", "—"),
                evaluated=summary.get("evaluated", "—"),
                time=f"{int(total_ms)} мс" if isinstance(total_ms, (int, float)) else "—",
            )
        )
    lines.append("")
    top = rows[0]
    results = _json(top["results"])
    if isinstance(results, list) and results:
        lines.append(f"**Кандидаты последнего прогона {top['run_id']}**")
        lines.append("")
        lines.append("| Тикер | Оценка | net expectancy | Стабильность | Сделок | Просадка |")
        lines.append("|---|---|---|---|---|---|")
        for candidate in results[:10]:
            lines.append(
                "| {ticker} | {score} | {exp} | {pos} | {trades} | {dd} |".format(
                    ticker=candidate.get("secid", candidate.get("instrument_id", "—")),
                    score=_num(candidate.get("score"), 3),
                    exp=_pct(candidate.get("net_expectancy")),
                    pos=_pct(candidate.get("share_positive_windows"), 1),
                    trades=candidate.get("trade_count", "—"),
                    dd=_pct(candidate.get("max_drawdown")),
                )
            )
        lines.append("")
    return lines


def _job_section(jobs: sqlite3.Connection | None) -> list[str]:
    lines = ["## Задачи", ""]
    rows = _rows(
        jobs,
        "SELECT kind, status, COUNT(*) AS n FROM jobs GROUP BY kind, status ORDER BY kind, status",
    )
    if not rows:
        lines.append("Задачи не найдены.")
        lines.append("")
        return lines
    lines.append("| Вид задачи | Статус | Количество |")
    lines.append("|---|---|---|")
    for row in rows:
        lines.append(f"| {row['kind']} | {row['status']} | {row['n']} |")
    lines.append("")
    recent = _rows(
        jobs,
        """
        SELECT job_id, kind, status, created_at, finished_at, progress, message
          FROM jobs
         ORDER BY created_at DESC
         LIMIT 10
        """,
    )
    if recent:
        lines.append("Последние задачи:")
        lines.append("")
        for row in recent:
            lines.append(
                "- {created} · {kind} · {status} · {message}".format(
                    created=str(row["created_at"] or "")[:19],
                    kind=row["kind"],
                    status=row["status"],
                    message=str(row["message"] or "")[:120],
                )
            )
        lines.append("")
    return lines


def metrics_section(data_dir: Path) -> list[str]:
    lines: list[str] = []
    lines.append("=" * 80)
    lines.append("ПОКАЗАТЕЛИ ОБУЧЕНИЯ И ЭКСПЛУАТАЦИИ")
    lines.append("=" * 80)
    lines.append("")
    lines.append(f"Каталог данных: {data_dir}")
    lines.append(f"Сформировано: {datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S')} UTC")
    lines.append("")

    connections: dict[str, sqlite3.Connection | None] = {}
    for key, filename in DB_FILES.items():
        path = data_dir / filename
        connection = _connect(path)
        connections[key] = connection
        state = "есть" if connection is not None else "нет"
        lines.append(f"- {key}: {path} ({state})")
    lines.append("")

    models = connections.get("models")
    lines.extend(_dataset_section(models))
    lines.extend(_experiment_section(models))
    lines.extend(_model_section(models))
    lines.extend(_screener_section(models))
    lines.extend(_job_section(connections.get("jobs")))

    for connection in connections.values():
        if connection is not None:
            connection.close()
    return lines


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", nargs="?", default=DEFAULT_OUTPUT, help="путь к .txt файлу")
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("TRAIDER_DATA_DIR") or str(DEFAULT_DATA_DIR),
        help="каталог с SQLite (по умолчанию TRAIDER_DATA_DIR или var)",
    )
    parser.add_argument(
        "--no-metrics",
        action="store_true",
        help="выгрузить только исходный код, без показателей обучения",
    )
    args = parser.parse_args(argv[1:])

    target = Path(args.output)
    output = (target if target.is_absolute() else (ROOT / target)).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    data_dir = Path(args.data_dir).expanduser().resolve()

    files = collect_files(output)
    total_bytes = 0
    generated_at = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")

    with output.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("Traider Pro — исходный код проекта и показатели обучения\n")
        handle.write(f"Сформировано: {generated_at} UTC\n")
        handle.write(f"Коммит: {git_commit()}\n")
        handle.write(f"Файлов исходного кода: {len(files)}\n")
        if not args.no_metrics:
            handle.write(f"Показатели: прочитаны из {data_dir}\n")
        handle.write("=" * 80 + "\n\n")

        if not args.no_metrics:
            for line in metrics_section(data_dir):
                handle.write(line + "\n")
            handle.write("\n" + "=" * 80 + "\n")
            handle.write("ИСХОДНЫЙ КОД\n")
            handle.write("=" * 80 + "\n")

        for path in files:
            relative = path.relative_to(ROOT).as_posix()
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                text = path.read_text(encoding="utf-8", errors="replace")
            total_bytes += len(text.encode("utf-8"))
            handle.write("\n" + "=" * 80 + "\n")
            handle.write(f"FILE: {relative}\n")
            handle.write("=" * 80 + "\n")
            handle.write(text)
            if not text.endswith("\n"):
                handle.write("\n")

    print(
        f"Wrote {len(files)} files ({total_bytes} chars) -> {output}"
        + ("" if args.no_metrics else f" with metrics from {data_dir}")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
