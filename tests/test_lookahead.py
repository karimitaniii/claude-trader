"""Perturbation ("shock") tests for look-ahead: change prices from some close onward and check that nothing
decided or held BEFORE that point moves. Unlike a unit test of one shift, these fail for any timing mistake in the
chain, e.g. a signal traded at the same close that produced it."""
import numpy as np
import pandas as pd
import pytest

from analysis.buy_below import dip_targets, mix_returns
from analysis.qqq_trend import positions
from risk import NO_LIMITS, RiskLimits, run_with_risk, trend_ok


def rising_bench(n=400, seed=0) -> pd.Series:
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2022-01-03", periods=n)
    return pd.Series(100 * np.cumprod(1 + 0.001 + rng.normal(0, 0.004, n)), index=idx)


def test_trend_position_through_day_t_ignores_closes_from_t_minus_1():
    bench = rising_bench()
    window = 50
    _, held = positions(trend_ok(bench, window))
    buggy_differs = False
    for t in (120, 200, 301):
        shocked = bench.copy()
        shocked.iloc[t - 1:] *= 0.3                      # crash from close t-1 on: below the average
        _, held_shocked = positions(trend_ok(shocked, window))
        # entered at close t-1 on the signal from close t-2: the t-1 crash cannot have influenced day t's position
        pd.testing.assert_series_equal(held.iloc[: t + 1], held_shocked.iloc[: t + 1])
        # negative control: a 1-bar lag (trading the signal at the close that produced it) WOULD leak here
        on, on_shocked = trend_ok(bench, window), trend_ok(shocked, window)
        buggy_differs |= not on.shift(1).fillna(True).iloc[: t + 1].equals(on_shocked.shift(1).fillna(True).iloc[: t + 1])
    assert buggy_differs, "the shock never flipped the signal, so this test could not detect a 1-bar lag"


def test_risk_layer_orders_ignore_prices_from_the_order_day_onward():
    rng = np.random.default_rng(3)
    n = 300
    idx = pd.bdate_range("2021-01-04", periods=n)
    close = pd.DataFrame(100 * np.cumprod(1 + rng.normal(0.0005, 0.02, (n, 3)), axis=0), index=idx, columns=list("ABC"))
    bench = rising_bench(n, seed=5).set_axis(idx)
    targets = pd.DataFrame(np.nan, index=idx, columns=close.columns)
    targets.iloc[5::10] = [0.4, 0.4, 0.2]
    groups = pd.Series({"A": "x", "B": "x", "C": "y"})
    limits = RiskLimits(max_position=0.35, group_caps=(("x", 0.6),), trend_window=40, selloff_gross=0.5,
                        kill_drawdown=0.2, kill_cooldown_days=5, kill_manual_reset=False)
    base = run_with_risk(close, targets, groups, bench, limits, cost_rate=0.001).orders
    for p in (60, 95, 150, 215):
        shocked_close, shocked_bench = close.copy(), bench.copy()
        shocked_close.iloc[p:] *= np.array([0.3, 1.5, 0.5])   # prices from day p onward move violently
        shocked_bench.iloc[p:] *= 0.4                         # and the benchmark falls below its trend
        shocked = run_with_risk(shocked_close, targets, groups, shocked_bench, limits, cost_rate=0.001).orders
        # the order placed at close p is decided from closes up to p-1 only
        pd.testing.assert_frame_equal(base.iloc[: p + 1], shocked.iloc[: p + 1])


def test_orders_around_a_manual_reset_ignore_prices_from_the_order_day_onward():
    idx = pd.bdate_range("2021-01-04", periods=120)
    close = pd.DataFrame({"A": 100.0}, index=idx)
    close.iloc[20:] = 60.0                                      # kill switch fires
    targets = pd.DataFrame(np.nan, index=idx, columns=["A"])
    targets.iloc[5::10] = 1.0
    limits = RiskLimits(max_position=1.0, group_caps=(), selloff_gross=1.0)
    args = (targets, pd.Series({"A": "x"}), close["A"], limits, 0.001)
    resets = [(idx[53], idx[55])]                               # applied on an order day
    base = run_with_risk(close, *args, resets=resets).orders
    assert base.iloc[45].isna().all() and base.iloc[55, 0] == 1.0
    shocked_close = close.copy()
    shocked_close.iloc[55:] *= 0.3
    shocked = run_with_risk(shocked_close, *args, resets=resets).orders
    pd.testing.assert_frame_equal(base.iloc[:56], shocked.iloc[:56])


def test_buy_below_orders_and_returns_ignore_prices_from_the_decision_day_onward():
    bench = rising_bench()
    window = 50
    targets = pd.DataFrame(np.nan, index=bench.index, columns=["A"])
    order_days = [120, 200, 301]
    targets.iloc[order_days] = 1.0
    args = (pd.Series({"A": "x"}),)
    base = dip_targets(targets, *args, bench, NO_LIMITS, window)
    rf = pd.Series(0.0, index=bench.index)
    # cost=0: day t's return also pays for the order filled at close t, which may legitimately depend on close t-1
    base_r = mix_returns(bench, rf, ~trend_ok(bench, window), cost=0.0)
    for t in order_days:
        shocked = bench.copy()
        shocked.iloc[t:] *= 0.3                           # crash from the order day's own close
        out = dip_targets(targets, *args, shocked, NO_LIMITS, window)
        pd.testing.assert_frame_equal(base.iloc[: t + 1], out.iloc[: t + 1])
        assert not trend_ok(shocked, window).iloc[t]      # negative control: using close t WOULD change the order
        assert trend_ok(bench, window).iloc[t]
        # QQQ rows: scaling closes from t-1 keeps day t's return, so only a leaked position could change it
        crashed = bench.copy()
        crashed.iloc[t - 1:] *= 0.3
        crashed_r = mix_returns(crashed, rf, ~trend_ok(crashed, window), cost=0.0)
        assert crashed_r.iloc[t] == pytest.approx(base_r.iloc[t])
        assert trend_ok(bench, window).iloc[t - 1] and not trend_ok(crashed, window).iloc[t - 1]  # negative control


def test_liquidity_mask_through_day_t_ignores_data_after_t():
    from us_universe import MIN_DOLLAR_VOLUME_USD, liquid_mask

    rng = np.random.default_rng(11)
    n = 120
    idx = pd.bdate_range("2023-01-02", periods=n)
    price = pd.DataFrame(rng.uniform(4.0, 8.0, (n, 3)), index=idx, columns=list("ABC"))
    dollar_volume = pd.DataFrame(rng.uniform(0.5, 2.0, (n, 3)) * MIN_DOLLAR_VOLUME_USD, index=idx, columns=price.columns)
    base = liquid_mask(price, dollar_volume)
    for t in (30, 61, 99):
        shocked_price, shocked_volume = price.copy(), dollar_volume.copy()
        shocked_price.iloc[t + 1:] = 1.0                  # everything after day t collapses
        shocked_volume.iloc[t + 1:] = 0.0
        pd.testing.assert_frame_equal(base.iloc[: t + 1], liquid_mask(shocked_price, shocked_volume).iloc[: t + 1])
        # negative control: the same shock from day t itself does change day t
        shocked_price.iloc[t] = 1.0
        assert not liquid_mask(shocked_price, shocked_volume).iloc[t].any()
        assert base.iloc[t].any()
