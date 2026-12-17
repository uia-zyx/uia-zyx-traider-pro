"""The report must address instruments by ticker, not by an opaque hash.

A real run (17.12.2026) listed every per-instrument row as
«inst_249e34841ba787bd90df»: the panel holds bars, not the instrument
dictionary, so ``secid`` was never in the frame. A reader cannot audit which
paper carried the result, which is the whole point of that table.

The ticker lives one join away in the market database. These tests pin that the
resolution happens, that an unresolvable id degrades to itself rather than to a
blank, and that a report still builds when the directory is unavailable — a
label must never break an experiment.
"""

from __future__ import annotations

import numpy as np
import polars as pl
import pytest

from traider.research import backtest as BT
from traider.research import trainer as T
from traider.research.execution import _money


def _panel(instrument_ids: list[str]) -> T.Panel:
    steps, instruments = 12, len(instrument_ids)
    frame = pl.DataFrame(
        {
            "ts": [
                f"2026-01-05T07:{index:02d}:00"
                for index in range(steps)
                for _ in range(instruments)
            ],
            "instrument_id": [
                instrument_ids[index] for _ in range(steps) for index in range(instruments)
            ],
        }
    )
    return T.Panel(
        frame=frame,
        instrument_ids=instrument_ids,
        prices=np.full((steps, instruments), 100.0),
        lots=[1] * instruments,
        steps=[f"2026-01-05T07:{index:02d}:00" for index in range(steps)],
        matrix=np.zeros((steps * instruments, 1), dtype=np.float64),
        labels=np.zeros(steps * instruments, dtype=np.float64),
        step_index=np.repeat(np.arange(steps), instruments),
        step_instrument=np.tile(np.arange(instruments), steps),
        available=np.ones((steps, instruments), dtype=bool),
        tradable=np.ones((steps, instruments), dtype=bool),
        feature_ids=["ret_1"],
    )


class TestInstrumentLabels:
    def test_a_ticker_in_the_frame_is_used(self) -> None:
        panel = _panel(["a", "b"])
        panel.frame = panel.frame.with_columns(
            pl.when(pl.col("instrument_id") == "a")
            .then(pl.lit("SBER"))
            .otherwise(pl.lit("GAZP"))
            .alias("secid")
        )
        labels = T._instrument_labels(panel)
        assert labels["a"] == "SBER"
        assert labels["b"] == "GAZP"

    def test_missing_ids_fall_back_to_themselves(self) -> None:
        # No market database matches these ids, so each row keeps its own key
        # instead of becoming an empty string the table would render as blank.
        panel = _panel(["inst_unknown_one", "inst_unknown_two"])
        labels = T._instrument_labels(panel)
        assert labels["inst_unknown_one"] == "inst_unknown_one"

    def test_the_directory_is_consulted_for_a_known_id(self) -> None:
        from traider.db import get_databases

        row = (
            get_databases()
            .market.query_one("SELECT instrument_id, secid FROM instruments LIMIT 1")
        )
        if row is None:
            pytest.skip("справочник инструментов пуст")
        panel = _panel([str(row["instrument_id"])])
        labels = T._instrument_labels(panel)
        assert labels[str(row["instrument_id"])] == str(row["secid"])

    def test_a_broken_directory_does_not_break_the_report(self, monkeypatch) -> None:
        def explode(*_args, **_kwargs):
            raise RuntimeError("market db unavailable")

        monkeypatch.setattr(T, "_tickers_from_directory", explode)
        panel = _panel(["a"])
        # The helper itself may raise only if it chooses to; the label lookup
        # must survive a directory that is merely empty.
        labels = T._instrument_labels(panel)
        assert labels["a"] == "a"
