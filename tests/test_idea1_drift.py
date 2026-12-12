import numpy as np
import pandas as pd
import pytest

from analysis import idea1_drift as drift
from risk import RiskLimits

SESSIONS = pd.bdate_range("2010-01-04", periods=120)


def flat_market(symbols=("A", "B"), price=100.0, adv=5e6, spread=0.001) -> drift.Market:
    def frame(value):
        return pd.DataFrame(value, index=SESSIONS, columns=list(symbols))

    return drift.Market(close=frame(price), adv=frame(adv), eligible=frame(True), half_spread=frame(spread),
                        volatility=frame(0.0), raw_close=frame(price))


def picks(*rows) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["cik", "symbol", "day", "reaction"])


QQQ = pd.Series(100.0, index=SESSIONS)
NO_INTEREST = pd.Series(0.0, index=SESSIONS)


def run(market, picked, **kwargs):
    return drift.simulate(market, picked, QQQ, kwargs.pop("rf", NO_INTEREST), start="2010-01-04", **kwargs)


def test_buys_the_session_after_the_signal_and_sells_40_sessions_later():
    result = run(flat_market(), picks((1, "A", 10, 0.2)))
    trade = result.trades.iloc[0]
    assert (trade["entry"], trade["exit"]) == (SESSIONS[11], SESSIONS[51])


def test_position_is_5_percent_and_costs_are_charged_both_ways():
    result = run(flat_market(), picks((1, "A", 10, 0.2)))
    fees = drift.SEC_FEE_RATE + drift.TAF_USD_PER_SHARE / 100
    assert result.equity.iloc[-1] == pytest.approx(10_000 - 500 * 0.001 - 500 * (0.001 + fees))
    doubled = run(flat_market(), picks((1, "A", 10, 0.2)), cost_multiplier=2.0)
    assert 10_000 - doubled.equity.iloc[-1] == pytest.approx(2 * (10_000 - result.equity.iloc[-1]))


def test_order_is_at_most_one_percent_of_average_dollar_volume():
    result = run(flat_market(adv=20_000.0), picks((1, "A", 10, 0.2)))
    assert result.trades.iloc[0]["paid"] == pytest.approx(200 * 1.001)


def test_impact_grows_with_the_square_root_of_order_size():
    market = flat_market(adv=50_000.0, spread=0.0)
    market.volatility.loc[:, :] = 0.02
    result = run(market, picks((1, "A", 10, 0.2)))
    assert result.trades.iloc[0]["cost_rate"] == pytest.approx(0.02 * (500 / 50_000) ** 0.5)


def test_largest_reactions_take_the_free_places_and_a_held_company_is_ignored():
    symbols = [f"S{i:02d}" for i in range(22)]
    rows = [(i, s, 10, i / 100) for i, s in enumerate(symbols)]
    result = run(flat_market(symbols), picks(*rows, (21, "S21", 20, 0.5)))
    assert len(result.trades) == drift.MAX_POSITIONS
    assert {"S00", "S01"}.isdisjoint(result.trades["symbol"])
    assert result.skipped["no_free_place"] == 2 and result.skipped["already_held"] == 1


def test_a_missing_close_on_the_exit_day_sells_at_the_next_one():
    market = flat_market()
    market.close.iloc[51:53, 0] = np.nan
    result = run(market, picks((1, "A", 10, 0.2)))
    assert result.trades.iloc[0]["exit"] == SESSIONS[53]


def test_cash_earns_the_t_bill_rate():
    result = run(flat_market(), picks(), rf=pd.Series(0.001, index=SESSIONS))
    assert result.equity.iloc[-1] == pytest.approx(10_000 * 1.001 ** (len(SESSIONS) - 1))


def test_kill_switch_sells_at_the_next_close_and_stays_out():
    market = flat_market()
    market.close.iloc[20:, 0] = 40.0
    result = run(market, picks((1, "A", 10, 0.2), (2, "B", 40, 0.2)),
                 limits=RiskLimits(kill_drawdown=0.02, trend_window=5))
    assert result.killed_on == SESSIONS[20]
    assert result.trades["exit"].tolist() == [SESSIONS[21]]
    assert result.skipped["kill_switch"] == 1


def test_signals_need_63_sessions_of_reactions_and_take_the_top_tenth():
    history = [(i, f"S{i}", i, i / 1000) for i in range(63)]
    found = picks(*history, (100, "LOW", 63, 0.01), (101, "HIGH", 63, 0.06), (102, "EARLY", 40, 9.0))
    assert drift.signals(found)["symbol"].tolist() == ["HIGH"]


def test_an_announcement_within_45_days_of_the_previous_one_is_ignored():
    market = flat_market(("A",))
    events = pd.DataFrame({"cik": 1, "accepted": pd.to_datetime(
        ["2010-02-01 21:30", "2010-03-18 21:30", "2010-05-04 21:30"], utc=True)})  # 45 and 47 days apart
    found = drift.reactions(events, {1: ["A"]}, market, QQQ)
    assert [SESSIONS[d].strftime("%m-%d") for d in found["day"]] == ["02-02", "05-05"]


def test_the_most_traded_share_class_is_used_and_the_500_largest_are_left_out():
    market = flat_market(("A", "B"))
    market.adv.loc[:, "B"] = 9e6
    events = pd.DataFrame({"cik": 1, "accepted": pd.to_datetime(["2010-02-01 21:30"], utc=True)})
    assert drift.reactions(events, {1: ["A", "B"]}, market, QQQ)["symbol"].tolist() == ["B"]

    dollars = pd.DataFrame({"big": 9e6, "small": 2e6}, index=SESSIONS)
    built = drift.build_market(market.close.set_axis(["big", "small"], axis=1), dollars / dollars * 101,
                               dollars / dollars * 99, dollars / dollars * 100, dollars / dollars * 100, dollars,
                               left_out=1)
    assert built.eligible.iloc[-1].tolist() == [False, True]


def test_corwin_schultz_matches_a_hand_calculation_and_has_a_floor():
    idx = SESSIONS[:2]
    high, low = pd.DataFrame({"A": [101.0, 101.0]}, index=idx), pd.DataFrame({"A": [99.0, 99.0]}, index=idx)
    close = pd.DataFrame({"A": [100.0, 100.0]}, index=idx)
    # equal ranges: beta = 2 ln(101/99)^2, gamma = ln(101/99)^2, so alpha = ln(101/99) and the spread is 2/100
    assert drift.corwin_schultz_half_spread(high, low, close).iloc[1, 0] == pytest.approx(0.01)
    assert drift.corwin_schultz_half_spread(close, close, close).iloc[1, 0] == drift.MIN_HALF_SPREAD


def test_a_series_with_a_non_positive_adjusted_close_is_never_used():
    good = pd.DataFrame(100.0, index=SESSIONS, columns=["A", "B"])
    broken = good.copy()
    broken.iloc[5, 1] = -1.0
    built = drift.build_market(broken, good, good, good, good, good * 1e5, left_out=0)
    assert built.close["B"].isna().all() and built.close["A"].notna().all()


def test_selling_after_a_window_with_no_volume_uses_the_last_positive_estimate():
    market = flat_market()
    market.adv.iloc[30:, 0] = 0.0
    result = run(market, picks((1, "A", 10, 0.2)))
    assert np.isfinite(result.equity).all() and result.equity.iloc[-1] > 9_990


def test_the_risk_layer_sizes_its_trims_from_the_previous_close():
    market = flat_market()
    market.close.iloc[20:, 0] = 400.0  # A quadruples to about 17% of equity, above the 15% cap
    limits = RiskLimits(kill_drawdown=1.0, trend_window=5)
    picked = picks((1, "A", 10, 0.2), (2, "B", 29, 0.2))
    base = run(market, picked, limits=limits)
    shocked = market.close.copy()
    shocked.iloc[30, 0] = 4000.0  # a jump on the order day itself must not change how much of A is sold
    after = run(drift.Market(**{**vars(market), "close": shocked}), picked, limits=limits)
    # only the sale on day 30 fills at the shocked price, so the extra proceeds measure the shares sold
    extra = after.trades.iloc[0]["proceeds"] - base.trades.iloc[0]["proceeds"]
    shares_bought = base.trades.iloc[0]["paid"] / 1.001 / 100
    weight_before = shares_bought * 400 / base.equity[SESSIONS[29]]
    fraction_sold = extra / 3600 / 0.999 / shares_bought
    assert fraction_sold == pytest.approx(1 - limits.max_position / weight_before, rel=0.01)


def test_no_buy_without_a_volatility_estimate_to_price_the_impact():
    market = flat_market()
    market.volatility.iloc[10, 0] = np.nan  # the session before the order
    result = run(market, picks((1, "A", 10, 0.2), (2, "B", 10, 0.1)))
    assert result.trades["symbol"].tolist() == ["B"]
    assert result.skipped["no_estimate"] == 1


def test_a_sale_without_a_volatility_estimate_uses_the_last_one():
    market = flat_market()
    market.volatility.iloc[:] = 0.02
    base = run(market, picks((1, "A", 10, 0.2)))
    market.volatility.iloc[50, 0] = np.nan  # the session before the exit
    result = run(market, picks((1, "A", 10, 0.2)))
    assert result.trades.iloc[0]["proceeds"] == pytest.approx(base.trades.iloc[0]["proceeds"])


def test_whether_the_risk_layer_trims_does_not_depend_on_todays_equity():
    market = flat_market(adv=5e6)
    market.adv.loc[:, "B"] = 30_000.0  # B's order is held to $300, so its weight depends on the equity it is divided by
    limits = RiskLimits(max_position=1.0, selloff_gross=0.0795, kill_drawdown=1.0, trend_window=5)
    picked = picks((1, "A", 10, 0.2), (2, "B", 29, 0.2))
    falling = QQQ.copy()
    falling.iloc[25:] = np.linspace(90.0, 50.0, len(SESSIONS) - 25)  # below trend: gross is capped at 7.95%, just under A's 5% plus B's 3%
    trimmed = []
    for price_today in (100.0, 160.0):
        close = market.close.copy()
        close.iloc[30, 0] = price_today
        # the data ends on the order day, before A's exit, so any proceeds of A come from a trim
        shortened = drift.Market(**{name: frame.iloc[:31] for name, frame in {**vars(market), "close": close}.items()})
        result = drift.simulate(shortened, picked, falling, NO_INTEREST, start="2010-01-04", limits=limits)
        trimmed.append(result.trades.iloc[0]["proceeds"] > 0)
    assert trimmed == [True, True]


def test_costs_on_the_first_session_count_against_the_return():
    result = drift.simulate(flat_market(), picks((1, "A", 10, 0.2)), QQQ, NO_INTEREST, start=str(SESSIONS[11].date()))
    rng = np.random.default_rng(3)
    factors = pd.DataFrame(rng.normal(0, 0.01, (len(SESSIONS), 7)), index=SESSIONS,
                           columns=["Mkt-RF", "SMB", "HML", "RMW", "CMA", "Mom", "RF"])
    qqq = pd.Series(100 * np.cumprod(1 + rng.normal(0, 0.01, len(SESSIONS))), index=SESSIONS)
    stats = drift.evaluate(result, qqq, NO_INTEREST, factors)
    assert stats["fit"].start == SESSIONS[11]
    years = len(result.equity) / 252
    assert stats["cagr"] == pytest.approx((result.equity.iloc[-1] / drift.START_EQUITY) ** (1 / years) - 1)
