"""The source dump must carry real training metrics, not just code.

The file is shipped to reviewers, so a silently empty metrics section would be
worse than no section: it would look like "the model has no results". These
tests build a tiny read-only database and assert the numbers actually appear.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "dump_project_code.py"


@pytest.fixture(scope="module")
def dump_module():
    spec = importlib.util.spec_from_file_location("dump_project_code", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _seed_models_db(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE dataset_manifests(
            manifest_id TEXT PRIMARY KEY, name TEXT, interval_min INTEGER,
            instruments TEXT, bar_count INTEGER, content_hash TEXT,
            coverage TEXT, created_at TEXT
        );
        CREATE TABLE experiments(
            experiment_id TEXT PRIMARY KEY, job_id TEXT, dataset TEXT, algorithm TEXT,
            status TEXT, config TEXT, metrics TEXT, created_at TEXT, finished_at TEXT,
            error TEXT
        );
        CREATE TABLE models(
            model_id TEXT PRIMARY KEY, name TEXT, algorithm TEXT, dataset TEXT,
            status TEXT, checkpoint_kind TEXT, checkpoint TEXT, created_at TEXT
        );
        CREATE TABLE screener_runs(
            run_id TEXT PRIMARY KEY, status TEXT, as_of TEXT, preset TEXT,
            horizon_min INTEGER, interval_min INTEGER, positions INTEGER,
            params TEXT, results TEXT, summary TEXT, created_at TEXT
        );
        """
    )
    connection.execute(
        "INSERT INTO dataset_manifests VALUES(?,?,?,?,?,?,?,?)",
        ("ds_1", "test set", 5, '["i0","i1"]', 1000, "hash", '{"ratio":0.97}', "2026-01-01T00:00:00Z"),
    )
    metrics = {
        "cv": {
            "fold_count": 2,
            "runs": 2,
            "net_pnl_pct_mean": -0.0123,
            "net_pnl_pct_std": 0.0045,
            "max_drawdown_worst": -0.0456,
            "turnover_mean": 3.2,
            "trade_count_mean": 41.0,
            "folds": [
                {
                    "fold": 0,
                    "seed": 42,
                    "metrics": {
                        "net_pnl_pct": -0.0155,
                        "max_drawdown": -0.0456,
                        "turnover": 3.1,
                        "trade_count": 40,
                        "n_train": 500,
                        "n_validation": 250,
                    },
                }
            ],
        },
        "test": {
            "available": True,
            "metrics": {
                "initial_cash": "1000000.00",
                "final_equity": "987654.32",
                "net_pnl": "-12345.68",
                "net_pnl_pct": -0.0123,
                "max_drawdown": -0.02,
                "turnover": 4.5,
                "trade_count": 77,
                "fees_paid": "555.00",
                "realized_pnl": "-100.00",
                "unrealized_pnl": "-200.00",
                "steps": 300,
                "partial_fills": 2,
            },
            "benchmarks": {
                "cash": {"net_pnl_pct": 0.0, "max_drawdown": 0.0, "trade_count": 0},
                "equal": {"net_pnl_pct": 0.0021, "max_drawdown": -0.01, "trade_count": 30},
            },
        },
        "warnings": ["Off-policy обучение не равно offline RL"],
    }
    connection.execute(
        "INSERT INTO experiments VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            "exp_dump_1",
            "job_1",
            "ds_1",
            "PPO",
            "succeeded",
            json.dumps({"folds": {"n_folds": 2, "horizon_bars": 3, "test_fraction": 0.2}}),
            json.dumps(metrics),
            "2026-01-01T00:00:00Z",
            "2026-01-01T00:05:00Z",
            None,
        ),
    )
    connection.execute(
        "INSERT INTO models VALUES(?,?,?,?,?,?,?,?)",
        (
            "mdl_dump_1",
            "PPO · technical · dump",
            "PPO",
            "ds_1",
            "candidate",
            "inference_artifact",
            json.dumps(
                {
                    "checksum": "a" * 64,
                    "bytes": 123456,
                    "load_check": {"loaded": True, "action": [0.1]},
                }
            ),
            "2026-01-01T00:05:00Z",
        ),
    )
    connection.execute(
        "INSERT INTO screener_runs VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            "scr_dump_1",
            "complete",
            "2026-01-01T10:00:00Z",
            "balanced",
            2600,
            60,
            5,
            json.dumps({"horizon_days": 5}),
            json.dumps([{"secid": "SBER", "score": 0.7, "net_expectancy": 0.01, "trade_count": 3}]),
            json.dumps({"universe_size": 10, "evaluated": 10, "timings_ms": {"read_ms": 100, "evaluate_ms": 50}}),
            "2026-01-01T10:01:00Z",
        ),
    )
    connection.commit()
    connection.close()


def test_metrics_section_contains_real_numbers(dump_module, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _seed_models_db(data_dir / "models.sqlite3")
    output = tmp_path / "dump.txt"

    exit_code = dump_module.main(
        ["dump_project_code.py", str(output), "--data-dir", str(data_dir)]
    )
    assert exit_code == 0
    text = output.read_text(encoding="utf-8")

    assert "ПОКАЗАТЕЛИ ОБУЧЕНИЯ И ЭКСПЛУАТАЦИИ" in text
    assert "ИСХОДНЫЙ КОД" in text
    # Experiment identifiers and measured values, not placeholders.
    assert "exp_dump_1" in text
    assert "-1.2300 %" in text, "CV mean net PnL must be rendered"
    assert "±0.4500 %" in text, "spread must keep its sign marker"
    assert "-4.5600 %" in text, "worst drawdown must come from max_drawdown_worst"
    assert "987654.32" in text, "final equity is an exact decimal string"
    assert "555.00" in text, "fees are reported"
    assert "cash" in text and "equal" in text, "benchmarks must be listed"
    assert "загрузка" not in text.lower() or "загружается" in text
    # Model artifact facts.
    assert "mdl_dump_1" in text
    assert "a" * 12 in text
    assert "123456 Б" in text
    # Screener timing is summed when total_ms is absent.
    assert "150 мс" in text
    assert "SBER" in text
    assert "5 дн." in text


def test_no_metrics_flag_produces_a_code_only_dump(dump_module, tmp_path: Path) -> None:
    output = tmp_path / "code-only.txt"
    exit_code = dump_module.main(
        ["dump_project_code.py", str(output), "--data-dir", str(tmp_path / "missing"), "--no-metrics"]
    )
    assert exit_code == 0
    text = output.read_text(encoding="utf-8")
    # The dump contains this very test file, so the marker string exists in the
    # source listing; only the document header matters here.
    header = "\n".join(text.splitlines()[:8])
    assert "ПОКАЗАТЕЛИ ОБУЧЕНИЯ" not in header
    assert "Показатели: прочитаны" not in header
    assert "FILE: " in text, "the source listing must still be there"
    assert "packages/core/traider/research/execution.py" in text


def test_missing_data_dir_is_reported_not_fatal(dump_module, tmp_path: Path) -> None:
    output = tmp_path / "missing.txt"
    exit_code = dump_module.main(
        ["dump_project_code.py", str(output), "--data-dir", str(tmp_path / "nope")]
    )
    assert exit_code == 0
    text = output.read_text(encoding="utf-8")
    assert "Эксперименты не найдены" in text
    assert "ИСХОДНЫЙ КОД" in text
