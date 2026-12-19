"""Research leverage accounting and read-only API contract."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import sys
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
from margin_research import replay
from traider.routers.research import margin_study


def scenario(leverage, gap=100):
    bars = np.array([[[100,100,100,100,1000000]],
                     [[100,100,100,100,1000000]],
                     [[gap,gap,gap,gap,1000000]]], dtype=float)
    a = SimpleNamespace(bars=bars, lots=np.array([1]),
                        clock=[datetime(2026,1,1,tzinfo=timezone.utc)+timedelta(hours=i) for i in range(3)])
    return replay(a,np.array([[2.],[0.],[0.]]),np.ones((3,1),bool),
                  np.array([1,-1,-1]),np.array([2,-1,-1]),np.arange(3),
                  threshold=1,stop=.05,target=.10,leverage=leverage)


def test_one_x_no_debt_and_leveraged_cost():
    unity= scenario(1)
    five= scenario(5)
    assert unity["interest"] == 0
    assert five["interest"] > 0
    assert five["fees"] > unity["fees"]
    assert five["net"] < unity["net"]
    assert five["fills"] == 2


def test_gap_can_exceed_equity():
    result=scenario(5,70)
    assert result["liquidations"] == 1
    assert result["net"] < -1
    assert result["drawdown"] > 1


def test_invalid_leverage():
    with pytest.raises(ValueError):
        scenario(6)


def test_margin_archive_api():
    for factor in range(1,6):
        result=margin_study(factor)
        assert result.research_only
        assert result.result.leverage == factor
        assert result.result.target_months <= len(result.result.months)
        assert len(result.symbols) == 30
