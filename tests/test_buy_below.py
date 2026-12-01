"""Tests for the buy-more-below-the-average research rule (no network)."""
import numpy as np
import pandas as pd
import pytest

from analysis.buy_below import dip_targets, mix_returns
from risk import NO_LIMITS, RiskLimits, trend_ok


def setup(n=60):
    idx = pd.bdate_range("2024-01-01", periods=n)
    bench = pd.Series(np.r_[np.linspace(100, 130, 30), np.linspace(90, 80, n - 30)], index=idx)
    targets = pd.DataFrame(np.nan, index=idx, columns=["A", "B"])
    targets.iloc[[20, 40]] = [0.5, 0.5]
    return targets, pd.Series({"A": "x", "B": "x"}), bench


def test_half_invested_above_the_average_and_full_below_it():
    targets, groups, bench = setup()
    out = dip_targets(targets, groups, bench, NO_LIMITS, window=10)
    assert out.iloc[20].sum() == pytest.approx(0.5)   # previous close above its average
    assert out.iloc[40].sum() == pytest.approx(1.0)   # previous close below it
    assert out.drop(out.index[[20, 40]]).isna().all().all()


def test_other_caps_still_apply_below_the_average():
    targets, groups, bench = setup()
    limits = RiskLimits(max_position=1.0, group_caps=(("x", 0.7),), selloff_gross=1.0)
    out = dip_targets(targets, groups, bench, limits, window=10)
    assert out.iloc[40].sum() == pytest.approx(0.7)


def test_mix_holds_half_above_and_all_below():
    _, _, bench = setup()
    rf = pd.Series(0.0, index=bench.index)
    r = mix_returns(bench, rf, ~trend_ok(bench, 10), cost=0.0)
    plain = bench.pct_change()
    assert r.iloc[25] == pytest.approx(0.5 * plain.iloc[25])
    assert r.iloc[50] == pytest.approx(plain.iloc[50])
