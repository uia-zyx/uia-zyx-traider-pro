"""Rank IC per decision moment: the metric a cross-sectional ranker is scored on.

A pooled Spearman over the whole test window mixes cross-sectional and time
variation. The 17.12.2026 run reported −0.034 pooled while the question that
matters is "within one moment, do higher scores correspond to higher forward
returns?". These tests pin the per-moment definition and its honesty rules:
constant targets are excluded, too few groups is "Недостаточно данных", and no
NaN is silently averaged away.
"""

from __future__ import annotations

import numpy as np
import pytest

from traider.research.trainer import rank_ic_by_moment


def _panel(scores: list[list[float]], labels: list[list[float]]):
    scores_matrix = np.array(scores, dtype=np.float64)
    labels_matrix = np.array(labels, dtype=np.float64)
    moments, instruments = scores_matrix.shape
    step_index = np.repeat(np.arange(moments), instruments)
    step_instrument = np.tile(np.arange(instruments), moments)
    return (
        scores_matrix.reshape(-1),
        labels_matrix.reshape(-1),
        step_index,
        step_instrument,
        np.arange(scores_matrix.size),
    )


class TestRankIC:
    def test_perfect_within_moment_ranking(self) -> None:
        scores, labels, step_index, step_instrument, rows = _panel(
            [[0.1, 0.2, 0.3], [0.3, 0.1, 0.2], [0.2, 0.3, 0.1]],
            [[0.01, 0.02, 0.03], [0.03, 0.01, 0.02], [0.02, 0.03, 0.01]],
        )
        report = rank_ic_by_moment(
            scores=scores,
            labels=labels,
            step_index=step_index,
            step_instrument=step_instrument,
            rows=rows,
        )
        assert report["status"] == "measured"
        assert report["mean"] == pytest.approx(1.0)
        assert report["median"] == pytest.approx(1.0)
        assert report["groups"] == 3

    def test_inverted_ranking_is_negative(self) -> None:
        scores, labels, step_index, step_instrument, rows = _panel(
            [[0.3, 0.2, 0.1], [0.2, 0.3, 0.1], [0.1, 0.3, 0.2]],
            [[0.01, 0.02, 0.03], [0.01, 0.03, 0.02], [0.02, 0.01, 0.03]],
        )
        report = rank_ic_by_moment(
            scores=scores, labels=labels, step_index=step_index,
            step_instrument=step_instrument, rows=rows,
        )
        assert report["mean"] < 0

    def test_constant_targets_are_excluded(self) -> None:
        scores, labels, step_index, step_instrument, rows = _panel(
            [[0.1, 0.2, 0.3], [0.1, 0.2, 0.3], [0.2, 0.3, 0.1]],
            [[0.01, 0.02, 0.03], [0.05, 0.05, 0.05], [0.02, 0.03, 0.01]],
        )
        report = rank_ic_by_moment(
            scores=scores, labels=labels, step_index=step_index,
            step_instrument=step_instrument, rows=rows,
        )
        # The second moment has no ranking to learn and must not dilute the rest.
        assert report["constant_groups"] == 1
        assert report["groups"] == 2
        assert report["mean"] == pytest.approx(1.0)

    def test_insufficient_groups_is_stated_not_zeroed(self) -> None:
        scores, labels, step_index, step_instrument, rows = _panel(
            [[0.1, 0.2, 0.3]],
            [[0.01, 0.02, 0.03]],
        )
        report = rank_ic_by_moment(
            scores=scores, labels=labels, step_index=step_index,
            step_instrument=step_instrument, rows=rows,
        )
        assert report["status"] == "insufficient"
        assert "mean" not in report
        assert "Недостаточно" in report["reason"] or "не измерена" in report["reason"]

    def test_confidence_interval_brackets_the_mean(self) -> None:
        rows_input = [
            [0.1, 0.2, 0.3], [0.3, 0.1, 0.2], [0.2, 0.3, 0.1],
            [0.15, 0.25, 0.35], [0.35, 0.15, 0.25],
        ]
        labels_input = [
            [0.01, 0.02, 0.03], [0.03, 0.01, 0.02], [0.02, 0.03, 0.01],
            [0.011, 0.021, 0.031], [0.031, 0.011, 0.021],
        ]
        scores, labels, step_index, step_instrument, rows = _panel(rows_input, labels_input)
        report = rank_ic_by_moment(
            scores=scores, labels=labels, step_index=step_index,
            step_instrument=step_instrument, rows=rows,
        )
        assert report["status"] == "measured"
        assert report["ci90_low"] <= report["mean"] <= report["ci90_high"]

    def test_no_nan_leaks_into_the_average(self) -> None:
        scores, labels, step_index, step_instrument, rows = _panel(
            [[0.1, np.nan, 0.3], [0.2, 0.3, 0.1]],
            [[0.01, 0.02, 0.03], [0.02, 0.03, 0.01]],
        )
        report = rank_ic_by_moment(
            scores=scores, labels=labels, step_index=step_index,
            step_instrument=step_instrument, rows=rows,
        )
        assert report["status"] == "measured"
        assert np.isfinite(report["mean"])
