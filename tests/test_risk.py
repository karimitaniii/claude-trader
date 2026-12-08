import numpy as np
import pandas as pd
import pytest

from risk import NO_LIMITS, KillSwitch, RiskLimits, apply_limits, run_with_risk, trend_ok

GROUPS = pd.Series({"A": "semis", "B": "semis", "C": "software", "D": "software"})


def w(**kw) -> pd.Series:
    return pd.Series({k: kw.get(k, 0.0) for k in "ABCD"})


# ---------- apply_limits ----------

def test_position_cap_clips_and_leaves_excess_in_cash():
    out, fired = apply_limits(w(A=0.4, C=0.3, D=0.3), GROUPS, RiskLimits(max_position=0.3, group_caps=()))
    assert out["A"] == pytest.approx(0.3)
    assert out.sum() == pytest.approx(0.9)
    assert any(f.startswith("position_cap") for f in fired)


def test_group_cap_scales_group_pro_rata():
    lim = RiskLimits(max_position=1.0, group_caps=(("semis", 0.5),))
    out, fired = apply_limits(w(A=0.45, B=0.30, C=0.25), GROUPS, lim)
    assert out["A"] + out["B"] == pytest.approx(0.5)
    assert out["A"] / out["B"] == pytest.approx(0.45 / 0.30)
    assert out["C"] == pytest.approx(0.25)
    assert any(f.startswith("group_cap") for f in fired)


def test_selloff_rule_only_when_trend_broken():
    lim = RiskLimits(max_position=1.0, group_caps=(), selloff_gross=0.5)
    target = w(A=0.25, B=0.25, C=0.25, D=0.25)
    on, _ = apply_limits(target, GROUPS, lim, trend_is_ok=True)
    off, fired = apply_limits(target, GROUPS, lim, trend_is_ok=False)
    assert on.sum() == pytest.approx(1.0)
    assert off.sum() == pytest.approx(0.5)
    assert any(f.startswith("selloff") for f in fired)


def test_gross_cap_and_long_only():
    out, _ = apply_limits(w(A=0.6, B=-0.2, C=0.6), GROUPS, RiskLimits(max_position=1.0, group_caps=(), max_gross=1.0))
    assert out["B"] == 0
    assert out.sum() == pytest.approx(1.0)


def test_limits_always_hold_for_random_targets():
    rng = np.random.default_rng(0)
    lim = RiskLimits(group_caps=(("semis", 0.5),))
    for _ in range(200):
        t = pd.Series(rng.uniform(-0.2, 0.6, 4), index=list("ABCD"))
        out, _ = apply_limits(t, GROUPS, lim, trend_is_ok=bool(rng.integers(2)))
        assert (out >= 0).all()
        assert (out <= lim.max_position + 1e-9).all()
        assert out[["A", "B"]].sum() <= 0.5 + 1e-9
        assert out.sum() <= lim.max_gross + 1e-9


def test_invalid_limits_rejected():
    with pytest.raises(ValueError):
        RiskLimits(max_position=1.5)


# ---------- trend ----------

def test_trend_ok_is_causal():
    s = pd.Series(np.r_[np.linspace(100, 120, 50), np.linspace(120, 60, 50)])
    a = trend_ok(s, 20)
    shocked = s.copy(); shocked.iloc[60:] = 1000.0
    pd.testing.assert_series_equal(a.iloc[:60], trend_ok(shocked, 20).iloc[:60])
    assert a.iloc[:19].all()  # no information yet -> no restriction


# ---------- kill switch ----------

def test_kill_switch_triggers_at_threshold_not_before():
    ks = KillSwitch(RiskLimits(kill_drawdown=0.25, kill_cooldown_days=3))
    assert ks.update(100.0, True) is None
    assert ks.update(76.0, True) is None
    assert ks.update(75.0, True) == "kill"
    assert ks.killed


def test_hard_stop_stays_killed_until_manual_reset():
    ks = KillSwitch(RiskLimits(kill_drawdown=0.25, kill_cooldown_days=3))
    ks.update(100.0, True); assert ks.update(70.0, True) == "kill"
    assert all(ks.update(200.0, True) is None for _ in range(500))  # never re-arms by itself
    assert ks.killed
    ks.reset(70.0)
    assert not ks.killed and ks.peak == 70.0


def test_auto_rearm_needs_cooldown_and_trend_then_resets_peak():
    ks = KillSwitch(RiskLimits(kill_drawdown=0.25, kill_cooldown_days=3, kill_manual_reset=False))
    ks.update(100.0, True); ks.update(70.0, True)
    assert [ks.update(70.0, True) for _ in range(2)] == [None, None]  # cooldown
    assert ks.update(70.0, False) is None                            # cooldown done, trend broken
    assert ks.update(70.0, True) == "rearm"
    assert ks.peak == 70.0
    assert ks.update(60.0, True) is None  # -14% from the new peak, not the old one


# ---------- run_with_risk ----------

def make_market(n=60, crash_at=30):
    idx = pd.bdate_range("2020-01-01", periods=n)
    a = np.r_[np.full(crash_at, 100.0), np.full(n - crash_at, 50.0)]  # A halves at crash_at
    close = pd.DataFrame({"A": a, "C": np.full(n, 100.0)}, index=idx)
    targets = pd.DataFrame(np.nan, index=idx, columns=close.columns)
    targets.iloc[[1, 40]] = [1.0, 0.0]  # strategy: all in A, and tries to buy again on day 40
    bench = pd.Series(100.0, index=idx)
    return close, targets, bench


def test_no_limits_passes_strategy_through_unchanged():
    close, targets, bench = make_market()
    run = run_with_risk(close, targets, pd.Series({"A": "x", "C": "y"}), bench, NO_LIMITS, cost_rate=0.0)
    pd.testing.assert_frame_equal(run.orders.dropna(how="all"), targets.dropna(how="all"))


def test_kill_switch_liquidates_next_day_and_overrides_strategy():
    close, targets, bench = make_market()
    lim = RiskLimits(max_position=1.0, group_caps=(), kill_drawdown=0.25, kill_cooldown_days=100)
    run = run_with_risk(close, targets, pd.Series({"A": "x", "C": "y"}), bench, lim, cost_rate=0.0)
    kill_day = run.events.loc[run.events["rule"] == "kill", "date"].item()
    assert kill_day == close.index[30]                      # decided at the crash close
    assert run.orders.loc[close.index[30]].isna().all()     # not traded the same day
    assert (run.orders.loc[close.index[31]] == 0).all()     # liquidated at the next close
    assert run.orders.loc[close.index[40]].isna().all()     # strategy's day-40 buy is blocked
    assert run.equity.iloc[-1] == pytest.approx(run.equity.iloc[31])  # in cash afterwards


def test_costs_are_charged_on_traded_notional():
    close, targets, bench = make_market(crash_at=60)
    run = run_with_risk(close, targets, pd.Series({"A": "x", "C": "y"}), bench, NO_LIMITS, cost_rate=0.001)
    assert run.equity.iloc[1] == pytest.approx(100_000 * (1 - 0.001))


def test_default_limits_are_the_agreed_ones():
    d = RiskLimits()
    assert (d.max_position, d.max_gross, d.selloff_gross, d.kill_drawdown) == (0.15, 1.0, 0.50, 0.25)
    assert (d.trend_window, d.kill_manual_reset, d.group_caps) == (200, True, ())


def test_a_close_exactly_on_the_average_is_not_a_selloff():
    assert trend_ok(pd.Series([100.0] * 5), window=3).all()


# ---------- missing data (audit items 39-41) ----------

def gap_market(a, c, rows):
    idx = pd.bdate_range("2020-01-01", periods=len(a))
    close = pd.DataFrame({"A": a, "C": c}, index=idx, dtype=float)
    targets = pd.DataFrame(np.nan, index=idx, columns=close.columns)
    for i, row in rows.items():
        targets.iloc[i] = row
    return close, targets, pd.Series(100.0, index=idx)


XY = pd.Series({"A": "x", "C": "y"})


def test_held_name_with_no_price_on_a_rebalance_day_is_kept_and_logged():
    close, targets, bench = gap_market([100, 100, np.nan, 100], [100] * 4, {1: [0.15, 0.0], 2: [0.0, 0.0]})
    run = run_with_risk(close, targets, XY, bench, RiskLimits(), cost_rate=0.0)
    assert run.equity.tolist() == pytest.approx([100_000] * 4)
    assert np.isnan(run.orders.iloc[2]["A"])  # no order can be sent without a price
    assert run.events.loc[run.events["rule"] == "no_price", "date"].item() == close.index[2]


@pytest.mark.parametrize("limits,trend_down", [
    (RiskLimits(max_position=0.6, max_gross=0.8), False),
    (RiskLimits(max_position=0.6, max_gross=1.0, group_caps=(("g", 0.7),)), False),
    (RiskLimits(max_position=0.6, selloff_gross=0.5, trend_window=2), True),
])
def test_untradable_holding_counts_against_the_caps(limits, trend_down):
    close, targets, bench = gap_market([100, 100, np.nan], [100] * 3, {1: [0.4, 0.0], 2: [0.0, 0.6]})
    if trend_down:
        bench = pd.Series([100.0, 90.0, 90.0], index=close.index)
    run = run_with_risk(close, targets, pd.Series({"A": "g", "C": "g"}), bench, limits, cost_rate=0.0)
    cap = 0.5 if trend_down else (0.7 if limits.group_caps else limits.max_gross)
    held_a = run.orders.iloc[1]["A"]
    assert run.orders.iloc[2]["C"] == pytest.approx(min(0.6, cap - held_a))


def test_liquidation_retries_until_the_unpriced_holding_is_sold():
    close, targets, bench = gap_market([100, 100, 50, np.nan, 50, 80], [100] * 6, {1: [1.0, 0.0]})
    run = run_with_risk(close, targets, XY, bench, RiskLimits(max_position=1.0), cost_rate=0.0)
    assert np.isnan(run.orders.iloc[3]["A"])
    assert run.orders.iloc[4]["A"] == 0
    assert run.equity.iloc[-1] == pytest.approx(50_000)


@pytest.mark.parametrize("values", [
    [100.0, 100.0, np.nan, 90.0, 80.0],  # gap inside the window
    [100.0, 90.0, 80.0, np.nan],         # latest close missing
    [np.nan] * 5,
    [],
])
def test_trend_ok_rejects_a_gappy_or_empty_benchmark(values):
    with pytest.raises(ValueError):
        trend_ok(pd.Series(values, dtype=float), window=3)


def test_trend_ok_allows_a_benchmark_that_starts_late():
    assert trend_ok(pd.Series([np.nan, np.nan, 100.0, 100.0, 100.0]), window=3).all()


@pytest.mark.parametrize("bad", [np.nan, np.inf])
@pytest.mark.parametrize("killed", [False, True])
def test_kill_switch_rejects_a_non_finite_equity(bad, killed):
    ks = KillSwitch(RiskLimits(), peak=100.0, killed=killed)
    with pytest.raises(ValueError):
        ks.update(bad, True)
    with pytest.raises(ValueError):
        ks.reset(bad)
    assert (ks.peak, ks.killed, ks.days_killed) == (100.0, killed, 0)


def test_reset_is_refused_unless_the_switch_has_fired():
    ks = KillSwitch(RiskLimits())
    ks.update(100.0, True)
    with pytest.raises(ValueError):
        ks.reset(80.0)
    assert ks.peak == 100.0


def test_auto_rearm_waits_until_the_liquidation_has_completed():
    close, targets, bench = gap_market([100, 100, 50, np.nan, np.nan, 50, 50], [100] * 7, {1: [1.0, 0.0]})
    lim = RiskLimits(max_position=1.0, kill_manual_reset=False, kill_cooldown_days=1)
    run = run_with_risk(close, targets, XY, bench, lim, cost_rate=0.0)
    assert run.orders.iloc[5]["A"] == 0
    assert run.events.loc[run.events["rule"] == "rearm", "date"].item() == close.index[5]


@pytest.mark.parametrize("drop", [False, True])
def test_run_with_risk_rejects_a_benchmark_gap(drop):
    close, targets, bench = gap_market([100] * 4, [100] * 4, {1: [0.1, 0.0]})
    bench.iloc[2] = np.nan
    with pytest.raises(ValueError):
        run_with_risk(close, targets, XY, bench.dropna() if drop else bench, RiskLimits(), cost_rate=0.0)


def test_group_cap_event_reports_held_and_new_exposure_together():
    lim = RiskLimits(max_position=1.0, group_caps=(("semis", 0.7),))
    _, fired = apply_limits(w(B=0.6), GROUPS, lim, held=w(A=0.4))
    assert fired == ["group_cap semis 100% -> 70%"]


@pytest.mark.parametrize("held", [pd.Series({"Z": 0.4}), pd.Series({"A": np.nan})])
def test_apply_limits_rejects_held_exposure_it_cannot_count(held):
    with pytest.raises(ValueError):
        apply_limits(w(C=0.1), GROUPS, RiskLimits(), held=held)


@pytest.mark.parametrize("limits,trend_is_ok", [
    (RiskLimits(max_position=1.0, group_caps=(("semis", 0.5),)), True),
    (RiskLimits(max_position=1.0, selloff_gross=0.5), False),
    (RiskLimits(max_position=1.0, max_gross=0.5), True),
])
def test_holding_already_over_a_cap_leaves_no_room_and_never_goes_short(limits, trend_is_ok):
    out, _ = apply_limits(w(B=0.3), GROUPS, limits, trend_is_ok, held=w(A=0.6))
    assert out["B"] == 0


@pytest.mark.parametrize("held", [w(A=-0.5), w(C=0.4)])  # a short, and a held name that also has a target
def test_apply_limits_rejects_a_short_or_still_targeted_holding(held):
    with pytest.raises(ValueError):
        apply_limits(w(C=0.1), GROUPS, RiskLimits(), held=held)


def test_a_zero_close_counts_as_missing():
    close, targets, bench = gap_market([100, 100, 0, 100], [100] * 4, {1: [0.15, 0.0], 2: [0.0, 0.0]})
    run = run_with_risk(close, targets, XY, bench, RiskLimits(), cost_rate=0.0)
    assert run.equity.tolist() == pytest.approx([100_000] * 4)
    assert np.isnan(run.orders.iloc[2]["A"])


def test_unpriced_new_target_takes_no_room_and_is_logged():
    close, targets, bench = gap_market([np.nan] * 3, [100] * 3, {1: [0.6, 0.6]})
    run = run_with_risk(close, targets, XY, bench, RiskLimits(max_position=0.6), cost_rate=0.0)
    assert run.orders.iloc[1]["C"] == pytest.approx(0.6)
    assert np.isnan(run.orders.iloc[1]["A"])
    assert "no_price" in set(run.events["rule"])


def test_a_holding_that_loses_its_price_between_rebalances_is_logged_once():
    close, targets, bench = gap_market([100, 100, np.nan, np.nan, np.nan], [100] * 5, {1: [0.15, 0.0]})
    run = run_with_risk(close, targets, XY, bench, RiskLimits(), cost_rate=0.0)
    assert run.events.loc[run.events["rule"] == "stale_price", "date"].tolist() == [close.index[2]]


@pytest.mark.parametrize("values", [[100.0, np.inf, 90.0, 80.0], [-np.inf, 100.0, 90.0]])
def test_trend_ok_rejects_an_infinite_close(values):
    with pytest.raises(ValueError):
        trend_ok(pd.Series(values), window=3)
