"""Perturbation ("shock") tests for look-ahead: change prices from some close onward and check that nothing
decided or held BEFORE that point moves. Unlike a unit test of one shift, these fail for any timing mistake in the
chain, e.g. a signal traded at the same close that produced it."""
import numpy as np
import pandas as pd

from risk import RiskLimits, run_with_risk


def rising_bench(n=400, seed=0) -> pd.Series:
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2022-01-03", periods=n)
    return pd.Series(100 * np.cumprod(1 + 0.001 + rng.normal(0, 0.004, n)), index=idx)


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


def test_a_missing_close_does_not_change_anything_earlier():
    idx = pd.bdate_range("2020-01-01", periods=30)
    close = pd.DataFrame({"A": np.linspace(100, 130, 30), "B": 100.0}, index=idx)
    targets = pd.DataFrame(np.nan, index=idx, columns=close.columns)
    targets.iloc[[1, 10, 20]] = [0.1, 0.1]
    args = (targets, pd.Series("x", index=close.columns), pd.Series(100.0, index=idx), RiskLimits())
    base = run_with_risk(close, *args, cost_rate=0.001)
    gappy = close.copy()
    gappy.iloc[20:, 0] = np.nan
    shocked = run_with_risk(gappy, *args, cost_rate=0.001)
    pd.testing.assert_frame_equal(base.orders.iloc[:20], shocked.orders.iloc[:20])
    pd.testing.assert_series_equal(base.equity.iloc[:20], shocked.equity.iloc[:20])


def test_a_gap_is_not_priced_from_later_closes():
    idx = pd.bdate_range("2020-01-01", periods=10)
    close = pd.DataFrame({"A": 100.0}, index=idx)
    close.iloc[4:7] = np.nan
    targets = pd.DataFrame(np.nan, index=idx, columns=close.columns)
    targets.iloc[[1, 5]] = 0.1
    args = (targets, pd.Series({"A": "x"}), pd.Series(100.0, index=idx), RiskLimits())
    base = run_with_risk(close, *args, cost_rate=0.001)
    later = close.copy()
    later.iloc[7:] = 500.0
    shocked = run_with_risk(later, *args, cost_rate=0.001)
    pd.testing.assert_frame_equal(base.orders.iloc[:7], shocked.orders.iloc[:7])
    pd.testing.assert_series_equal(base.equity.iloc[:7], shocked.equity.iloc[:7])


def test_drift_signals_and_trades_ignore_data_from_the_order_day_onward():
    from analysis import idea1_drift as drift

    rng = np.random.default_rng(17)
    n, symbols = 420, [f"S{i}" for i in range(30)]
    idx = pd.bdate_range("2010-01-04", periods=n)
    close = pd.DataFrame(50 * np.cumprod(1 + rng.normal(0.0005, 0.02, (n, 30)), axis=0), index=idx, columns=symbols)
    dollars = pd.DataFrame(rng.uniform(2e6, 9e6, (n, 30)), index=idx, columns=symbols)
    qqq, rf = rising_bench(n, seed=2).set_axis(idx), pd.Series(0.0001, index=idx)
    cik_symbols = {i: [s] for i, s in enumerate(symbols)}
    events = pd.DataFrame([(i, idx[d].tz_localize("UTC") + pd.Timedelta(hours=22)) for i in range(30)
                           for d in range(3 + i, n, 63)], columns=["cik", "accepted"])

    def pipeline(prices, volume):
        market = drift.build_market(prices, prices * 1.01, prices * 0.99, prices, prices, volume, left_out=3)
        found = drift.reactions(events, cik_symbols, market, qqq)
        picked = drift.signals(found)
        return picked, drift.simulate(market, picked, qqq, rf, start="2010-01-04", limits=RiskLimits())

    picked, base = pipeline(close, dollars)
    assert len(base.trades) > 10
    # days with a signal, so each shock has something it could wrongly change
    for p in [int(d) for d in picked["day"].iloc[[5, len(picked) // 2, -3]]]:
        shocked_close, shocked_dollars = close.copy(), dollars.copy()
        shocked_close.iloc[p:] *= rng.uniform(0.3, 3.0, (n - p, 30))
        shocked_dollars.iloc[p:] *= rng.uniform(0.01, 100.0, (n - p, 30))
        shocked_picked, shocked = pipeline(shocked_close, shocked_dollars)
        pd.testing.assert_frame_equal(picked[picked["day"] < p], shocked_picked[shocked_picked["day"] < p])
        pd.testing.assert_series_equal(base.equity.loc[: idx[p - 1]], shocked.equity.loc[: idx[p - 1]])
        # the orders at close p are chosen from data up to p-1
        bought = [run.trades.loc[run.trades["entry"] == idx[p], "symbol"].tolist() for run in (base, shocked)]
        assert bought[0] == bought[1]
        # negative control: the same shock does change what is signalled on day p itself
        assert picked[picked["day"] == p]["reaction"].tolist() != shocked_picked[shocked_picked["day"] == p][
            "reaction"].tolist()
