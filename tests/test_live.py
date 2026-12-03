import errno
import inspect
import json
import math
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

import broker
import live
from broker import PaperSimBroker
from signals import target_weights, targets_from_signal_day


@pytest.fixture(autouse=True)
def isolated_files(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(live, "LOG_DIR", tmp_path / "logs")


# ---------- pure helpers ----------

def test_completed_bars_drops_todays_partial_bar():
    idx = pd.to_datetime(["2026-11-20", "2026-11-23", "2026-11-24"])
    df = pd.DataFrame({"A": [1, 2, 3]}, index=idx)
    assert live.completed_bars(df, pd.Timestamp("2026-11-24")).index[-1] == pd.Timestamp("2026-11-23")


def test_previous_month_end_is_last_trading_day_of_prior_month():
    idx = pd.bdate_range("2026-10-20", "2026-11-24")
    assert live.previous_month_end(idx, pd.Timestamp("2026-11-24")) == pd.Timestamp("2026-10-30")


def test_live_targets_equal_backtest_row():
    rng = np.random.default_rng(0)
    idx = pd.bdate_range("2015-01-01", periods=400)
    close = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.02, (400, 6)), axis=0)), index=idx, columns=list("ABCDEF"))
    bt = target_weights(close, top_n=3, lookback=126, skip=21)
    trade_day = bt.dropna(how="all").index[-1]
    signal_day = close.index[close.index.get_loc(trade_day) - 1]
    live_row = targets_from_signal_day(close, signal_day, top_n=3, lookback=126, skip=21)
    pd.testing.assert_series_equal(live_row, bt.loc[trade_day], check_names=False)


def test_plan_orders_whole_shares_sells_first_and_idempotent_ids():
    target = pd.Series({"A": 0.5, "B": 0.5})
    prices = pd.Series({"A": 100.0, "B": 30.0, "C": 50.0})
    orders = live.plan_orders(target, {"A": 100.0, "C": 10.0}, prices, 100_000.0, "20261124")
    by = {o.symbol: o for o in orders}
    assert orders[0].side == "sell"
    assert (by["A"].side, by["A"].qty) == ("buy", 400)      # 50k / 100 = 500 shares, hold 100
    assert (by["B"].side, by["B"].qty) == ("buy", 1666)     # floor(50k / 30)
    assert (by["C"].side, by["C"].qty) == ("sell", 10)      # not a target any more
    assert by["C"].client_order_id == "tm-20261124-C-sell"
    assert live.plan_orders(target, {"A": 100.0, "C": 10.0}, prices, 100_000.0, "20261124") == orders


def test_plan_orders_never_exceeds_equity():
    target = pd.Series({"A": 0.5, "B": 0.5})
    prices = pd.Series({"A": 333.0, "B": 77.7})
    orders = live.plan_orders(target, {}, prices, 10_000.0, "x")
    assert sum(o.qty * prices[o.symbol] for o in orders) <= 10_000.0


def test_plan_orders_refuses_target_without_price():
    with pytest.raises(ValueError):
        live.plan_orders(pd.Series({"A": 1.0}), {}, pd.Series({"A": np.nan}), 1000.0, "x")


# ---------- paper-only safety ----------

def test_broker_is_hardcoded_to_paper():
    src = inspect.getsource(broker.AlpacaPaperBroker.__init__)
    assert "paper=True" in src and "paper=False" not in src
    assert "paper=False" not in inspect.getsource(live)


def test_broker_refuses_without_keys(monkeypatch):
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)
    with pytest.raises(RuntimeError):
        broker.AlpacaPaperBroker()


# ---------- end-to-end run with a fake broker and synthetic data ----------

def fake_market(monkeypatch, n=400, crash=False):
    rng = np.random.default_rng(1)
    idx = pd.bdate_range(end="2026-11-24", periods=n)
    close = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0.001, 0.015, (n, 6)), axis=0)), index=idx, columns=list("ABCDEF"))
    eligible = pd.DataFrame(True, index=idx, columns=close.columns)
    bench = pd.DataFrame({"QQQ": np.linspace(100, 200, n)}, index=idx)
    monkeypatch.setattr(live, "load_universe", lambda kind, refresh: (close, eligible))
    monkeypatch.setattr(live, "unpriced_members", lambda days: [])
    monkeypatch.setattr(live, "unpriced_symbols", lambda symbols, day: [])
    monkeypatch.setattr(live, "load_prices", lambda tickers, refresh: bench)
    monkeypatch.setattr(live, "symbol_groups", lambda syms: pd.Series("software", index=list(syms)))
    monkeypatch.setattr(live, "PARAMS", {"top_n": 3, "lookback": 126, "skip": 21})
    return close


def events(tmp_logs):
    return [json.loads(l) for f in sorted(tmp_logs.glob("*.jsonl")) for l in f.read_text().splitlines()]


def test_dry_run_plans_but_submits_nothing(monkeypatch):
    fake_market(monkeypatch)
    live.STATE_FILE.write_text(json.dumps(KILLED))
    b = PaperSimBroker()
    live.run(b, submit=False, now=datetime(2026, 11, 24, 12, 0, tzinfo=live.ET))
    kinds = [e["kind"] for e in events(live.LOG_DIR)]
    assert "dry_run" in kinds and "order_submitted" not in kinds
    assert alerts() == []  # complete data warns about nothing
    assert b.submitted == []
    assert json.loads(live.STATE_FILE.read_text())["last_rebalance_month"] is None


def test_submit_rebalances_once_per_month(monkeypatch):
    fake_market(monkeypatch)
    b = PaperSimBroker()
    when = datetime(2026, 11, 24, 12, 0, tzinfo=live.ET)
    live.run(b, submit=True, now=when)
    n = len(b.submitted)
    assert n == 3 and all(o.side == "buy" for o in b.submitted)
    live.run(b, submit=True, now=when)  # second run same month: nothing new
    assert len(b.submitted) == n
    assert "no_rebalance" in [e["kind"] for e in events(live.LOG_DIR)]


def test_kill_switch_liquidates_and_blocks_until_manual_reset(monkeypatch):
    fake_market(monkeypatch)
    b = PaperSimBroker(equity=100_000.0, positions={"A": 10.0})
    live.run(b, submit=True, now=datetime(2026, 11, 23, 12, 0, tzinfo=live.ET))  # sets peak 100k
    b._equity = 70_000.0
    b.submitted.clear()
    live.run(b, submit=True, now=datetime(2026, 11, 24, 12, 0, tzinfo=live.ET))
    assert [(o.symbol, o.side) for o in b.submitted] == [("A", "sell")]
    log = events(live.LOG_DIR)
    assert any(e["kind"] == "alert" and "KILL SWITCH" in e["message"] for e in log)
    assert json.loads(live.STATE_FILE.read_text())["kill"]["killed"] is True


def test_only_a_liquidation_asks_to_go_out_early(monkeypatch):
    fake_market(monkeypatch)
    asked = []
    b = PaperSimBroker(equity=100_000.0, positions={"A": 10.0})
    b.can_submit_order = lambda allow_early=False: asked.append(allow_early) or (True, "")
    live.run(b, submit=True, now=datetime(2026, 11, 23, 12, 0, tzinfo=live.ET))  # a rebalance
    assert asked and not any(asked)
    asked.clear()
    b._equity = 70_000.0
    live.run(b, submit=True, now=datetime(2026, 11, 24, 12, 0, tzinfo=live.ET))  # the kill switch
    assert asked == [True]


def test_the_cutoff_is_checked_again_after_the_attempt_is_recorded():
    # recording the attempt writes state; a slow write or a sleeping laptop must not carry the first order past the cutoff
    b = PaperSimBroker()
    answers = iter([(True, ""), (False, "only 14 min to close")])
    b.can_submit_order = lambda allow_early=False: next(answers)
    recorded, undone = [], []
    sent = live.submit_all(b, [broker.OrderRequest("A", 1, "buy", "tm-x")], True,
                           before_first_send=lambda: recorded.append(True) or (lambda: undone.append(True)))
    assert sent is False and recorded == [True] and undone == [True] and b.submitted == []


def test_a_refusal_before_any_order_leaves_the_day_unused_so_a_retry_can_send():
    # the second cutoff check fails (e.g. a clock call times out) after the attempt was saved, with nothing sent
    today = pd.Timestamp("2026-12-02")
    state, saved = {"last_submit_day": None}, []
    b = PaperSimBroker()
    answers = iter([(True, ""), (False, "clock unreachable")])
    b.can_submit_order = lambda allow_early=False: next(answers)
    order = broker.OrderRequest("A", 1, "buy", "tm-x")
    sent = live.submit_all(b, [order], True, lambda: live.record_attempt(state, today, saved.append))
    assert sent is False and b.submitted == []
    assert state["last_submit_day"] is None and saved[-1]["last_submit_day"] is None  # memory and disk both undone

    b.can_submit_order = lambda allow_early=False: (True, "")  # the retry, clock healthy
    assert live.submit_all(b, [order], True, lambda: live.record_attempt(state, today, saved.append)) is True
    assert len(b.submitted) == 1 and state["last_submit_day"] == "2026-12-02"


def test_an_undo_that_cannot_save_keeps_the_day_used_and_says_nothing_was_sent():
    today = pd.Timestamp("2026-12-02")
    state, saves = {"last_submit_day": None}, []

    def save(s):
        saves.append(s)
        if len(saves) > 1:  # the first save records the attempt, the second is the undo
            raise OSError("disk full")

    b = PaperSimBroker()
    answers = iter([(True, ""), (False, "clock unreachable")])
    b.can_submit_order = lambda allow_early=False: next(answers)
    sent = live.submit_all(b, [broker.OrderRequest("A", 1, "buy", "tm-x")], True,
                           lambda: live.record_attempt(state, today, save))
    assert sent is False and b.submitted == [] and state["last_submit_day"] == "2026-12-02"
    alerts = [e["message"] for e in events(live.LOG_DIR) if e["kind"] == "alert"]
    assert any("0 of 1 orders were attempted" in m and "day stays used" in m for m in alerts)


def test_a_failed_send_keeps_the_day_used():
    # once a POST was attempted (even one that raised) the outcome is unknown: the day stays used
    today = pd.Timestamp("2026-12-02")
    state = {"last_submit_day": None}
    b = PaperSimBroker()
    b.submit_market_order = lambda o: (_ for _ in ()).throw(TimeoutError("no answer"))
    live.submit_all(b, [broker.OrderRequest("A", 1, "buy", "tm-x")], True,
                    lambda: live.record_attempt(state, today, lambda s: None))
    assert state["last_submit_day"] == "2026-12-02"


def test_stale_data_aborts_with_alert(monkeypatch):
    fake_market(monkeypatch)
    b = PaperSimBroker()
    live.run(b, submit=True, now=datetime(2026, 12, 15, 12, 0, tzinfo=live.ET))
    assert b.submitted == []
    assert any(e["kind"] == "alert" and "stale" in e["message"] for e in events(live.LOG_DIR))


def test_unpriced_member_aborts_without_orders(monkeypatch):
    fake_market(monkeypatch)
    monkeypatch.setattr(live, "unpriced_members", lambda days: ["A"])
    b = PaperSimBroker(positions={"A": 10.0})
    live.run(b, submit=True, now=datetime(2026, 11, 24, 12, 0, tzinfo=live.ET))
    assert b.submitted == []
    assert any(e["kind"] == "alert" and "no price" in e["message"] for e in events(live.LOG_DIR))
    assert json.loads(live.STATE_FILE.read_text())["last_rebalance_month"] is None  # a re-run can still rebalance


def test_unpriced_target_aborts_without_orders(monkeypatch):
    fake_market(monkeypatch)
    # every target lacks a real price on the last bar, e.g. it left the index after the signal day
    last_bar = pd.Timestamp("2026-11-23")
    monkeypatch.setattr(live, "unpriced_symbols", lambda symbols, day: sorted(symbols) if day == last_bar else [])
    b = PaperSimBroker()
    live.run(b, submit=True, now=datetime(2026, 11, 24, 12, 0, tzinfo=live.ET))
    assert b.submitted == []
    assert any(e["kind"] == "alert" and "for target" in e["message"] for e in events(live.LOG_DIR))
    assert json.loads(live.STATE_FILE.read_text())["last_rebalance_month"] is None


def unpriced_in(monkeypatch, close, blanks, joined={}):
    """A market where `blanks` {symbol: [days]} have no real price and `joined` {symbol: day} became members that day."""
    raw = close.copy()
    for symbol, days in blanks.items():
        raw.loc[days, symbol] = np.nan
    eligible = pd.DataFrame(True, index=close.index, columns=close.columns)
    for symbol, day in joined.items():
        eligible.loc[eligible.index < day, symbol] = False
    monkeypatch.setattr(live, "load_universe", lambda kind, refresh: (close, eligible))
    monkeypatch.setattr(live, "unpriced_symbols", lambda syms, day: [s for s in syms if pd.isna(raw.at[day, s])])
    return eligible


def lookback_and_skip(close):  # the two closes momentum divides (fake PARAMS), for the 10-30 signal
    signal = close.index.get_loc(pd.Timestamp("2026-10-30"))
    return close.index[signal - 126], close.index[signal - 21]


def history_alerts():
    return [m for m in alerts() if "momentum history" in m]


@pytest.mark.parametrize("submit", [True, False])
@pytest.mark.parametrize("which", [0, 1])  # the lookback day, the skip day
def test_member_unpriced_on_a_momentum_day_aborts(monkeypatch, which, submit):
    close = fake_market(monkeypatch)
    day = lookback_and_skip(close)[which]
    unpriced_in(monkeypatch, close, {"A": [day]}, joined={"A": day})  # a member from that very day
    b = PaperSimBroker()
    live.run(b, submit=submit, now=NOON)
    assert b.submitted == []
    assert not any(e["kind"] == "planned_order" for e in events(live.LOG_DIR))
    (message,) = history_alerts()
    assert "aborting" in message and f"{{'{day.date()}': ['A']}}" in message
    assert json.loads(live.STATE_FILE.read_text())["last_rebalance_month"] is None


@pytest.mark.parametrize("submit", [True, False])
def test_later_joiner_without_history_warns_but_still_trades(monkeypatch, submit):
    close = fake_market(monkeypatch)
    start, skip = lookback_and_skip(close)
    unpriced_in(monkeypatch, close, {"A": [start, skip], "B": [start]},
                joined={"A": pd.Timestamp("2026-10-30"), "B": start + pd.Timedelta(days=1)})
    b = PaperSimBroker()
    live.STATE_FILE.write_text(json.dumps(KILLED))  # saved state: no missing-file alert
    live.run(b, submit=submit, now=NOON)
    assert len(b.submitted) == (3 if submit else 0)
    log = events(live.LOG_DIR)
    (warned,) = [i for i, e in enumerate(log) if e["kind"] == "alert"]
    assert "Not aborting" in log[warned]["message"] and "before submitting" not in log[warned]["message"]
    assert f"{{'{start.date()}': ['A', 'B'], '{skip.date()}': ['A']}}" in log[warned]["message"]
    assert warned < next(i for i, e in enumerate(log) if e["kind"] == "planned_order")


def test_gap_aborts_even_beside_later_joiners(monkeypatch):
    close = fake_market(monkeypatch)
    start, skip = lookback_and_skip(close)
    later = pd.Timedelta(days=1)
    unpriced_in(monkeypatch, close, {"A": [start], "B": [skip], "C": [skip]},
                joined={"A": start + later, "C": skip + later})  # only B is a real gap, on the second day
    b = PaperSimBroker()
    live.run(b, submit=True, now=NOON)
    assert b.submitted == []
    (message,) = history_alerts()
    assert "aborting" in message and f"{{'{skip.date()}': ['B']}}" in message


def test_non_member_without_history_is_ignored(monkeypatch):
    close = fake_market(monkeypatch)
    eligible = unpriced_in(monkeypatch, close, {"A": list(lookback_and_skip(close))})
    eligible.loc[:"2026-10-30", "A"] = False  # not a member on the signal day; joining later does not count
    live.STATE_FILE.write_text(json.dumps(KILLED))
    live.run(PaperSimBroker(), submit=False, now=NOON)
    assert alerts() == []


def test_history_warning_is_logged_even_without_a_signal(monkeypatch):
    close = fake_market(monkeypatch)
    start, _ = lookback_and_skip(close)
    close.loc[:start] = np.nan  # every name newly listed: nothing can be scored
    unpriced_in(monkeypatch, close, {}, joined={s: start + pd.Timedelta(days=1) for s in close})
    live.STATE_FILE.write_text(json.dumps(KILLED))  # saved state: no missing-file alert
    live.run(PaperSimBroker(), submit=False, now=NOON)
    first, second = alerts()
    assert "momentum history" in first and "no valid signal" in second


def test_history_shorter_than_the_lookback_is_no_signal_not_a_crash(monkeypatch):
    fake_market(monkeypatch)
    monkeypatch.setitem(live.PARAMS, "lookback", 1000)
    live.STATE_FILE.write_text(json.dumps(KILLED))  # saved state: no missing-file alert
    live.run(PaperSimBroker(), submit=False, now=NOON)
    assert alerts() == ["no valid signal on 2026-10-30"]


@pytest.mark.parametrize("submit", [True, False])
@pytest.mark.parametrize("short, before_signal, runs", [  # which download lacks the rows, counted from 10-30
    ("stocks", [55], False),
    ("stocks", [126], False),     # the lookback day itself
    ("stocks", [0], False),       # the month-end row: 10-29 would pass for the signal day
    ("stocks", [-5], False),      # after the signal day
    ("QQQ", [126], False),
    ("QQQ", [80, 55], False),     # every date is listed
    ("QQQ", [127], True),         # older than the lookback: no score uses it
])
def test_trading_days_must_match_the_benchmark(monkeypatch, short, before_signal, runs, submit):
    close = fake_market(monkeypatch)
    bench = live.load_prices(["QQQ"], refresh=True)
    signal = close.index.get_loc(pd.Timestamp("2026-10-30"))
    days = close.index[[signal - n for n in before_signal]]
    if short == "stocks":
        close = close.drop(days)
        eligible = pd.DataFrame(True, index=close.index, columns=close.columns)
        monkeypatch.setattr(live, "load_universe", lambda kind, refresh: (close, eligible))
    else:
        monkeypatch.setattr(live, "load_prices", lambda tickers, refresh: bench.drop(days))
    b = PaperSimBroker()
    live.run(b, submit=submit, now=NOON)
    assert bool(b.submitted) is (runs and submit)
    assert any(e["kind"] == "planned_order" for e in events(live.LOG_DIR)) is runs
    other = "QQQ" if short == "stocks" else "stocks"
    listed = f"{{'only in {other}': {[str(d.date()) for d in days]}}}"  # says which download has the extra dates
    assert any("trading days differ" in m and listed in m for m in alerts()) is not runs
    assert (json.loads(live.STATE_FILE.read_text())["last_rebalance_month"] is None) is not (runs and submit)


@pytest.mark.parametrize("repeated", ["stocks", "QQQ"])
@pytest.mark.parametrize("before_signal", [0, 60])
def test_repeated_date_aborts_without_orders(monkeypatch, repeated, before_signal):
    close = fake_market(monkeypatch)
    bench = live.load_prices(["QQQ"], refresh=True)
    day = close.index[close.index.get_loc(pd.Timestamp("2026-10-30")) - before_signal]
    if repeated == "stocks":
        close = pd.concat([close, close.loc[[day]]]).sort_index()
        eligible = pd.DataFrame(True, index=close.index, columns=close.columns)
        monkeypatch.setattr(live, "load_universe", lambda kind, refresh: (close, eligible))
    else:
        monkeypatch.setattr(live, "load_prices", lambda tickers, refresh: pd.concat([bench, bench.loc[[day]]]).sort_index())
    b = PaperSimBroker()
    live.STATE_FILE.write_text(json.dumps(KILLED))  # saved state: no missing-file alert
    live.run(b, submit=True, now=NOON)
    assert b.submitted == []
    (message,) = alerts()
    assert f"{{'repeated in {repeated}': ['{day.date()}']}}" in message and "aborting" in message


def test_short_stock_download_names_the_days_it_lacks(monkeypatch):
    close = fake_market(monkeypatch)
    signal = close.index.get_loc(pd.Timestamp("2026-10-30"))
    cut = close.iloc[signal - 100:]  # fewer rows than the lookback
    eligible = pd.DataFrame(True, index=cut.index, columns=cut.columns)
    monkeypatch.setattr(live, "load_universe", lambda kind, refresh: (cut, eligible))
    live.STATE_FILE.write_text(json.dumps(KILLED))  # saved state: no missing-file alert
    live.run(PaperSimBroker(), submit=False, now=NOON)
    (message,) = alerts()
    assert "only in QQQ" in message and str(close.index[signal - 126].date()) in message


def test_day_check_clamps_to_the_first_row_when_history_is_short():
    idx = pd.bdate_range("2026-01-01", periods=10)  # shorter than the real lookback
    assert live.mismatched_days(idx, idx.drop(idx[1]), idx[-1]) == {"only in stocks": [str(idx[1].date())]}


def test_no_prior_month_data_aborts_without_orders(monkeypatch):
    fake_market(monkeypatch)
    monkeypatch.setattr(live, "previous_month_end", lambda index, today: None)
    b = PaperSimBroker(positions={"A": 10.0})
    live.run(b, submit=True, now=datetime(2026, 11, 24, 12, 0, tzinfo=live.ET))
    assert b.submitted == []
    assert any(e["kind"] == "alert" and "before this month" in e["message"] for e in events(live.LOG_DIR))
    assert not any(e["kind"] == "error" for e in events(live.LOG_DIR))


def test_missing_previous_session_aborts(monkeypatch):
    fake_market(monkeypatch)  # last bar 2026-11-24
    b = PaperSimBroker()
    b.previous_session = lambda today: datetime(2026, 11, 25).date()
    live.run(b, submit=True, now=datetime(2026, 11, 26, 12, 0, tzinfo=live.ET))
    assert b.submitted == []
    assert any(e["kind"] == "alert" and "previous session" in e["message"] for e in events(live.LOG_DIR))


# ---------- failure handling ----------

KILLED = {"last_rebalance_month": None, "last_kill_check": None, "logged_orders": [],
          "kill": {"peak": 100_000.0, "killed": False, "days_killed": 0}}
NOON = datetime(2026, 11, 24, 12, 0, tzinfo=live.ET)


def alerts():
    return [e["message"] for e in events(live.LOG_DIR) if e["kind"] == "alert"]


def down(*args, **kwargs):
    raise ConnectionError("down")


@pytest.mark.parametrize("failing", ["prices", "order history"])
def test_kill_switch_liquidates_even_when_a_data_source_is_down(monkeypatch, failing):
    fake_market(monkeypatch)
    live.STATE_FILE.write_text(json.dumps(KILLED))
    b = PaperSimBroker(equity=60_000.0, positions={"A": 10.0})
    if failing == "prices":
        monkeypatch.setattr(live, "load_universe", down)
    else:
        b.orders_since = down
    with pytest.raises(ConnectionError):
        live.run(b, submit=True, now=NOON)
    assert [(o.symbol, o.side) for o in b.submitted] == [("A", "sell")]
    assert json.loads(live.STATE_FILE.read_text())["kill"]["killed"] is True


@pytest.mark.parametrize("positions", [{"A": 10.0}, {}])
def test_active_kill_switch_alerts_on_every_run(monkeypatch, positions):
    fake_market(monkeypatch)
    live.STATE_FILE.write_text(json.dumps(KILLED))
    b = PaperSimBroker(equity=60_000.0, positions=positions)
    live.run(b, submit=False, now=NOON)
    live.run(b, submit=False, now=NOON)  # same day, e.g. the --submit run after the dry run
    assert sum("KILL SWITCH" in m for m in alerts()) == 2


@pytest.mark.parametrize("cut", [slice(-60, None), slice(None, -2)])  # too short / ends a day before the stocks (today's bar is dropped)
def test_unusable_benchmark_aborts_without_orders(monkeypatch, cut):
    fake_market(monkeypatch)
    bench = live.load_prices(["QQQ"], refresh=True).iloc[cut]
    monkeypatch.setattr(live, "load_prices", lambda tickers, refresh: bench)
    b = PaperSimBroker()
    live.run(b, submit=True, now=NOON)
    assert b.submitted == [] and any("QQQ history" in m for m in alerts())
    assert not any(e["kind"] == "error" for e in events(live.LOG_DIR))


def test_account_holding_qqq_is_left_alone(monkeypatch):
    fake_market(monkeypatch)
    live.STATE_FILE.write_text(json.dumps(KILLED))
    b = PaperSimBroker(equity=60_000.0, positions={"QQQ": 10.0})
    live.run(b, submit=True, now=NOON)
    assert b.submitted == [] and any("wrong account" in m for m in alerts())
    assert json.loads(live.STATE_FILE.read_text())["kill"]["killed"] is False  # its equity is not ours either


@pytest.mark.parametrize("submit", [False, True])
def test_every_order_is_printed_before_anything_is_sent(monkeypatch, capsys, submit):
    fake_market(monkeypatch)
    b = PaperSimBroker()
    live.run(b, submit=submit, now=NOON)
    out = capsys.readouterr().out
    planned = [e for e in events(live.LOG_DIR) if e["kind"] == "planned_order"]
    assert len(planned) == 3 and all(f"symbol={e['symbol']}" in out and f"qty={e['qty']}" in out for e in planned)
    if submit:
        assert out.rindex("[planned_order]") < out.index("[order_submitted]")


def test_cutoff_is_checked_before_each_order(monkeypatch):
    fake_market(monkeypatch)
    b = PaperSimBroker()
    b.can_submit_order = lambda: (not b.submitted, "past the order cutoff")
    live.run(b, submit=True, now=NOON)
    assert len(b.submitted) == 1
    assert any("not submitting" in m and "1 of 3" in m for m in alerts())
    assert json.loads(live.STATE_FILE.read_text())["last_rebalance_month"] is None


def test_kill_state_is_on_disk_before_any_order_is_sent(monkeypatch):
    fake_market(monkeypatch)
    live.STATE_FILE.write_text(json.dumps(KILLED))
    b = PaperSimBroker(equity=60_000.0, positions={"A": 10.0})
    seen = []
    send = b.submit_market_order
    b.submit_market_order = lambda o: seen.append(json.loads(live.STATE_FILE.read_text())["kill"]["killed"]) or send(o)
    live.run(b, submit=True, now=NOON)
    assert seen == [True]  # a closed terminal or power cut later in the run cannot forget the kill


def test_clock_error_mid_batch_stops_and_says_how_far_it_got(monkeypatch):
    fake_market(monkeypatch)
    b = PaperSimBroker()
    calls = []

    def clock():
        calls.append(1)
        return down() if len(calls) == 3 else (True, "")  # 1st: before order 1, 2nd: again after the attempt is saved

    b.can_submit_order = clock
    live.run(b, submit=True, now=NOON)
    assert len(b.submitted) == 1
    assert any("not submitting" in m and "1 of 3" in m for m in alerts())
    assert [e["where"] for e in events(live.LOG_DIR) if e["kind"] == "error"] == ["cutoff_check"]
    assert json.loads(live.STATE_FILE.read_text())["last_rebalance_month"] is None


@pytest.mark.parametrize("submit", [False, True])
@pytest.mark.parametrize("held", [{"A": 10.0}, {}])
def test_killed_run_only_ever_sells_what_it_holds(monkeypatch, submit, held):
    fake_market(monkeypatch)
    live.STATE_FILE.write_text(json.dumps(KILLED))
    b = PaperSimBroker(equity=60_000.0, positions=held)
    live.run(b, submit=submit, now=NOON)
    assert [(o.symbol, o.side) for o in b.submitted] == ([("A", "sell")] if submit and held else [])
    assert not any(e["kind"] == "signal" for e in events(live.LOG_DIR))


def test_rejected_order_leaves_the_month_open(monkeypatch):
    fake_market(monkeypatch)
    b = PaperSimBroker()
    send, tried = b.submit_market_order, []

    def flaky(o):
        tried.append(o)
        if len(tried) == 1:
            raise RuntimeError("rejected")
        return send(o)

    b.submit_market_order = flaky
    live.run(b, submit=True, now=NOON)
    assert len(b.submitted) == 2  # the rest still go
    assert json.loads(live.STATE_FILE.read_text())["last_rebalance_month"] is None
    assert any("order failed" in m for m in alerts())


@pytest.mark.parametrize("status", ["rejected", "canceled", "expired"])
def test_unfilled_order_alerts_once(monkeypatch, status):
    fake_market(monkeypatch)
    b = PaperSimBroker()
    b.orders_since = lambda since: [{"client_order_id": "tm-x", "status": status, "filled_qty": 0}]
    live.run(b, submit=False, now=NOON)
    live.run(b, submit=False, now=NOON)
    assert sum(e["kind"] == "order_final" for e in events(live.LOG_DIR)) == 1
    assert sum(f"ended {status}" in m for m in alerts()) == 1


@pytest.mark.parametrize("rows, runs", [(199, False), (200, True)])
def test_benchmark_needs_the_full_trend_window_at_the_signal_day(monkeypatch, rows, runs):
    fake_market(monkeypatch)
    full = live.load_prices(["QQQ"], refresh=True)
    through_signal = len(full.loc[:"2026-10-30"])  # the month-end signal day for a November run
    bench = full.iloc[through_signal - rows:]
    monkeypatch.setattr(live, "load_prices", lambda tickers, refresh: bench)
    b = PaperSimBroker()
    live.run(b, submit=True, now=NOON)
    assert bool(b.submitted) is runs
    assert any("QQQ history" in m for m in alerts()) is not runs


def test_stocks_behind_the_benchmark_abort(monkeypatch):
    close = fake_market(monkeypatch)
    eligible = pd.DataFrame(True, index=close.index, columns=close.columns)
    monkeypatch.setattr(live, "load_universe", lambda kind, refresh: (close.iloc[:-2], eligible.iloc[:-2]))
    b = PaperSimBroker()
    live.run(b, submit=True, now=NOON)
    assert b.submitted == [] and any("QQQ history" in m for m in alerts())


def disk_full(state):
    raise OSError("disk full")


def test_kill_liquidates_even_if_the_state_cannot_be_saved(monkeypatch):
    fake_market(monkeypatch)
    live.STATE_FILE.write_text(json.dumps(KILLED))
    monkeypatch.setattr(live, "save_state", disk_full)
    b = PaperSimBroker(equity=60_000.0, positions={"A": 10.0})
    with pytest.raises(OSError):  # still loud: the final save fails too
        live.run(b, submit=True, now=NOON)
    assert [(o.symbol, o.side) for o in b.submitted] == [("A", "sell")]
    assert any("could not save" in m for m in alerts())


def test_no_rebalance_if_the_state_cannot_be_saved(monkeypatch):
    fake_market(monkeypatch)
    monkeypatch.setattr(live, "save_state", disk_full)
    b = PaperSimBroker()
    with pytest.raises(OSError):
        live.run(b, submit=True, now=NOON)
    assert b.submitted == []  # an unrecorded month would be traded again


def test_interrupted_save_keeps_the_previous_state(monkeypatch):
    live.save_state({"kill": "old"})
    monkeypatch.setattr("os.replace", disk_full_replace)
    with pytest.raises(OSError):
        live.save_state({"kill": "new"})
    assert live.load_state() == {"kill": "old"}


def disk_full_replace(src, dst):
    raise OSError("interrupted")


def unwritable_logs(monkeypatch, tmp_path):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("")
    monkeypatch.setattr(live, "LOG_DIR", blocker / "logs")


def test_no_rebalance_if_saving_fails_after_a_dry_run(monkeypatch):
    fake_market(monkeypatch)
    b = PaperSimBroker()
    live.run(b, submit=False, now=NOON)
    monkeypatch.setattr(live, "save_state", disk_full)
    with pytest.raises(OSError):
        live.run(b, submit=True, now=NOON)
    assert b.submitted == []


def test_kill_liquidates_on_a_completely_full_disk(monkeypatch, tmp_path, capsys):
    fake_market(monkeypatch)
    live.STATE_FILE.write_text(json.dumps(KILLED))
    monkeypatch.setattr(live, "save_state", disk_full)
    unwritable_logs(monkeypatch, tmp_path)
    b = PaperSimBroker(equity=60_000.0, positions={"A": 10.0})
    with pytest.raises(OSError):
        live.run(b, submit=True, now=NOON)
    assert [(o.symbol, o.side) for o in b.submitted] == [("A", "sell")]
    assert "could not write the log" in capsys.readouterr().err


def test_no_rebalance_without_a_writable_log(monkeypatch, tmp_path):
    fake_market(monkeypatch)
    unwritable_logs(monkeypatch, tmp_path)
    b = PaperSimBroker()
    with pytest.raises(OSError):
        live.run(b, submit=True, now=NOON)
    assert b.submitted == []


def test_benchmark_missing_the_signal_day_aborts(monkeypatch):
    fake_market(monkeypatch)
    bench = live.load_prices(["QQQ"], refresh=True).drop(pd.Timestamp("2026-10-30"))
    monkeypatch.setattr(live, "load_prices", lambda tickers, refresh: bench)
    b = PaperSimBroker()
    live.run(b, submit=True, now=NOON)
    assert b.submitted == [] and any("signal day" in m for m in alerts())


@pytest.mark.parametrize("status, kind", [("filled", "fill"), ("rejected", "order_final")])
def test_order_event_is_retried_until_it_is_written(monkeypatch, tmp_path, status, kind):
    fake_market(monkeypatch)
    good = live.LOG_DIR
    b = PaperSimBroker()
    b.orders_since = lambda since: [{"client_order_id": "tm-x", "status": status, "filled_qty": 1}]
    unwritable_logs(monkeypatch, tmp_path)
    live.run(b, submit=False, now=NOON)
    assert json.loads(live.STATE_FILE.read_text())["logged_orders"] == []
    monkeypatch.setattr(live, "LOG_DIR", good)
    live.run(b, submit=False, now=NOON)
    live.run(b, submit=False, now=NOON)
    assert sum(e["kind"] == kind for e in events(good)) == 1


def test_order_is_retried_if_only_its_alert_was_not_written(monkeypatch):
    fake_market(monkeypatch)
    b = PaperSimBroker()
    b.orders_since = lambda since: [{"client_order_id": "tm-x", "status": "rejected", "filled_qty": 0}]
    write = live.log_event
    monkeypatch.setattr(live, "log_event", lambda kind, **data: False if kind == "alert" else write(kind, **data))
    live.run(b, submit=False, now=NOON)
    assert json.loads(live.STATE_FILE.read_text())["logged_orders"] == []
    monkeypatch.setattr(live, "log_event", write)
    live.run(b, submit=False, now=NOON)
    assert sum("ended rejected" in m for m in alerts()) == 1
    assert json.loads(live.STATE_FILE.read_text())["logged_orders"] == ["tm-x"]


# ---------- wrong-account guard ----------

OWN, OTHER = "PA-TEST-MOMENTUM", "PA-TEST-TREND"
KILLED_STATE = json.dumps({"last_rebalance_month": None, "last_kill_check": None, "logged_orders": [],
                           "kill": {"peak": 100_000.0, "killed": True, "days_killed": 1}})
NOON = datetime(2026, 11, 24, 12, 0, tzinfo=live.ET)


def accounts(monkeypatch, own=OWN, other=OTHER):
    for name, value in (("ALPACA_ACCOUNT_NUMBER", own), ("ALPACA_TREND_ACCOUNT_NUMBER", other)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


REFUSED = [(None, OTHER, OWN), ("  ", OTHER, OWN), (OWN, OTHER, OTHER), (OWN, OTHER, ""), (None, OTHER, ""),
           (OWN, OWN.lower(), OWN)]


@pytest.mark.parametrize("own, other, actual", REFUSED,
                         ids=["unset", "blank", "other account", "empty number", "unset and empty", "same twice"])
@pytest.mark.parametrize("saved", [KILLED_STATE, None], ids=["killed", "no state"])
@pytest.mark.parametrize("submit", [True, False], ids=["submit", "dry run"])  # a dry run writes the kill state too
def test_wrong_account_is_refused_before_state_or_orders(monkeypatch, capsys, own, other, actual, saved, submit):
    fake_market(monkeypatch)
    accounts(monkeypatch, own, other)
    if saved:
        live.STATE_FILE.write_text(saved)
    b = PaperSimBroker(positions={"A": 10.0}, account=actual)
    with pytest.raises(SystemExit) as exc:
        live.run(b, submit=submit, now=NOON)
    assert exc.value.code == 1 and b.submitted == []
    assert (live.STATE_FILE.read_text() if live.STATE_FILE.exists() else None) == saved
    assert any("ALPACA_ACCOUNT_NUMBER" in m and "NOT being liquidated" in m for m in alerts())
    out = capsys.readouterr()
    logged = out.out + out.err + json.dumps(events(live.LOG_DIR))
    assert "pa-test" not in logged.lower()  # account numbers are never printed or logged


def test_account_lookup_failure_is_refused_with_an_alert(monkeypatch, capsys):
    accounts(monkeypatch)
    b = PaperSimBroker(positions={"A": 10.0}, account=OWN)

    def rejected():
        raise RuntimeError(f"no such account {OWN}")  # any error type, not only network ones

    monkeypatch.setattr(b, "account_number", rejected)
    with pytest.raises(SystemExit):
        live.run(b, submit=True, now=NOON)
    out = capsys.readouterr()
    assert OWN not in out.out + out.err + json.dumps(events(live.LOG_DIR))  # an error message can carry the number
    assert b.submitted == [] and not live.STATE_FILE.exists()
    assert any("cannot verify" in m for m in alerts())


def test_right_account_still_liquidates_when_market_data_is_down(monkeypatch, capsys):
    accounts(monkeypatch)
    monkeypatch.setattr(live, "load_universe", down)
    live.STATE_FILE.write_text(KILLED_STATE)
    b = PaperSimBroker(positions={"A": 10.0}, account=f" {OWN.lower()} ")  # case and spaces do not matter
    with pytest.raises(ConnectionError):
        live.run(b, submit=True, now=NOON)
    assert [(o.symbol, o.side) for o in b.submitted] == [("A", "sell")]
    out = capsys.readouterr()
    assert "pa-test" not in (out.out + out.err + json.dumps(events(live.LOG_DIR))).lower()  # nor on success


@pytest.mark.parametrize("actual, allowed", [(OWN, True), (OTHER, False)])
def test_reset_kill_switch_checks_the_account(monkeypatch, actual, allowed):
    accounts(monkeypatch)
    live.STATE_FILE.write_text(KILLED_STATE)
    monkeypatch.setattr(live, "AlpacaPaperBroker", lambda: PaperSimBroker(equity=70_000.0, account=actual))
    monkeypatch.setattr("sys.argv", ["live.py", "--reset-kill-switch"])
    if allowed:
        live.main()
        assert json.loads(live.STATE_FILE.read_text())["kill"] == {"peak": 70_000.0, "killed": False, "days_killed": 0}
    else:
        with pytest.raises(SystemExit):
            live.main()
        assert live.STATE_FILE.read_text() == KILLED_STATE


def test_offline_needs_no_account_number(monkeypatch, tmp_path):
    accounts(monkeypatch, None, None)
    monkeypatch.setattr(live, "ROOT", tmp_path)
    monkeypatch.setattr("sys.argv", ["live.py", "--offline", "--reset-kill-switch"])
    state = tmp_path / "state" / "offline_state.json"
    state.parent.mkdir()
    state.write_text(KILLED_STATE)
    live.main()
    assert json.loads(state.read_text())["kill"]["killed"] is False


# ---------- the orders follow the strategy and the risk layer ----------

LAST_BAR, SIGNAL_DAY = pd.Timestamp("2026-11-23"), pd.Timestamp("2026-10-30")  # for a run at NOON


def test_live_trades_the_documented_parameters():
    assert live.PARAMS == {"top_n": 8, "lookback": 252, "skip": 21}  # DECISIONS.md: the untuned backtest defaults


@pytest.mark.parametrize("equity, killed", [(75_000.0, True), (75_001.0, False)])
def test_kill_switch_fires_at_25_percent_below_the_peak(monkeypatch, equity, killed):
    fake_market(monkeypatch)
    live.STATE_FILE.write_text(json.dumps(KILLED))  # peak 100k, not yet killed
    live.run(PaperSimBroker(equity=equity), submit=False, now=NOON)
    assert json.loads(live.STATE_FILE.read_text())["kill"]["killed"] is killed


def assert_each_ordered_at_weight(broker_, close, weight, equity=100_000.0):
    """Every order buys exactly the whole shares `weight` of equity pays for at the last close."""
    ordered = {o.symbol: (o.side, o.qty) for o in broker_.submitted}
    assert ordered == {s: ("buy", math.floor(weight * equity / close.at[LAST_BAR, s])) for s in ordered}


@pytest.mark.parametrize("group, top_n, per_name", [
    ("software", 3, 0.15),       # 33% each, cut by the position cap
    ("hardware", 3, 0.35 / 3),   # then 45% together, cut by the hardware cap
    ("semis", 6, 0.50 / 6),      # 90% together, cut by the semis cap
])
def test_orders_respect_the_position_and_group_caps(monkeypatch, group, top_n, per_name):
    close = fake_market(monkeypatch)
    monkeypatch.setitem(live.PARAMS, "top_n", top_n)
    monkeypatch.setattr(live, "symbol_groups", lambda syms: pd.Series(group, index=list(syms)))
    b = PaperSimBroker()
    live.run(b, submit=True, now=NOON)
    assert len(b.submitted) == top_n
    assert_each_ordered_at_weight(b, close, per_name)


@pytest.mark.parametrize("dip_day, per_name", [(SIGNAL_DAY, 0.50 / 6), (LAST_BAR, 0.15)])
def test_sell_off_rule_uses_the_trend_on_the_signal_day(monkeypatch, dip_day, per_name):
    close = fake_market(monkeypatch)
    monkeypatch.setitem(live.PARAMS, "top_n", 6)  # six names at the 15% cap: 90% unless the sell-off rule cuts it
    live.load_prices(["QQQ"], refresh=True).loc[dip_day, "QQQ"] = 50.0  # below its average on this one day
    b = PaperSimBroker()
    live.run(b, submit=True, now=NOON)
    assert len(b.submitted) == 6
    assert_each_ordered_at_weight(b, close, per_name)


@pytest.mark.parametrize("member", [True, False])
def test_only_members_on_the_signal_day_are_bought(monkeypatch, member):
    close = fake_market(monkeypatch)
    close["A"] = 100 * np.exp(0.008 * np.arange(len(close)))  # by far the strongest momentum
    live.load_universe("pit", refresh=True)[1].loc[SIGNAL_DAY, "A"] = member
    b = PaperSimBroker()
    live.run(b, submit=True, now=NOON)
    assert len(b.submitted) == 3
    assert ("A" in {o.symbol for o in b.submitted}) is member


@pytest.mark.parametrize("days_before_signal, bought", [(21, True), (20, False)])
def test_momentum_skips_exactly_the_last_21_days(monkeypatch, days_before_signal, bought):
    close = fake_market(monkeypatch)
    jump_day = close.index[close.index.get_loc(SIGNAL_DAY) - days_before_signal]
    close["A"] = np.where(close.index < jump_day, 100.0, 1000.0)  # flat but for one jump: it counts only if not skipped
    b = PaperSimBroker()
    live.run(b, submit=True, now=NOON)
    assert len(b.submitted) == 3
    assert ("A" in {o.symbol for o in b.submitted}) is bought


@pytest.mark.parametrize("signal_close, per_name", [(149.76, 0.15), (149.74, 0.50 / 6)])
def test_sell_off_rule_uses_the_200_day_average(monkeypatch, signal_close, per_name):
    close = fake_market(monkeypatch)
    monkeypatch.setitem(live.PARAMS, "top_n", 6)
    bench = live.load_prices(["QQQ"], refresh=True)
    day = bench.index.get_loc(SIGNAL_DAY)
    # The two closes sit either side of the 200-day average (149.75): any other window flips one of them.
    bench["QQQ"] = 100.0
    bench.iloc[day - 99:day, 0] = 200.0
    bench.iloc[day, 0] = signal_close
    b = PaperSimBroker()
    live.run(b, submit=True, now=NOON)
    assert len(b.submitted) == 6
    assert_each_ordered_at_weight(b, close, per_name)


def test_runner_loads_fresh_point_in_time_tech_data(monkeypatch):
    fake_market(monkeypatch)
    calls = []
    for name in ("load_universe", "load_prices"):
        fake = getattr(live, name)
        monkeypatch.setattr(live, name,
                            lambda what, refresh, fake=fake: calls.append((what, refresh)) or fake(what, refresh))
    live.run(PaperSimBroker(), submit=False, now=NOON)
    assert calls == [("pit", True), (["QQQ"], True)]


class FrozenClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOON


def test_offline_run_leaves_the_real_state_and_logs_alone(monkeypatch, tmp_path):
    fake_market(monkeypatch)
    monkeypatch.setattr(live, "datetime", FrozenClock)  # main() passes no time to run()
    real_state, real_logs = tmp_path / "state" / "live_state.json", tmp_path / "logs"
    real_state.parent.mkdir()
    real_state.write_text(json.dumps(KILLED))
    monkeypatch.setattr(live, "ROOT", tmp_path)
    monkeypatch.setattr(live, "STATE_FILE", real_state)
    monkeypatch.setattr(live, "LOG_DIR", real_logs)
    monkeypatch.setattr("sys.argv", ["live.py", "--offline"])
    live.main()
    assert real_state.read_text() == json.dumps(KILLED)
    assert not list(real_logs.glob("*.jsonl"))  # offline logs go in a folder below, never beside the real ones
    assert (tmp_path / "state" / "offline_state.json").exists()
    assert list((real_logs / "offline").glob("*.jsonl"))


# ---------- one rebalance batch per day, and no buys after a failed sell ----------

NEXT_DAY = datetime(2026, 11, 25, 12, 0, tzinfo=live.ET)


def rejecting(symbol_or_side, **kwargs):
    """A broker that refuses the first order whose symbol or side matches and accepts the rest."""
    b = PaperSimBroker(**kwargs)
    send, refused = b.submit_market_order, []

    def submit(o):
        if not refused and symbol_or_side in (o.symbol, o.side):
            refused.append(o)
            raise RuntimeError("rejected")
        return send(o)

    b.submit_market_order = submit
    return b


def test_no_second_batch_the_same_day_after_a_refused_order(monkeypatch):
    fake_market(monkeypatch)
    b = rejecting("buy")
    live.run(b, submit=True, now=NOON)
    sent = len(b.submitted)
    live.run(b, submit=True, now=NOON)
    assert len(b.submitted) == sent
    assert "already attempted today" in alerts()[-1]


def test_the_next_day_can_retry_a_refused_order(monkeypatch):
    fake_market(monkeypatch)
    b = rejecting("buy")
    live.run(b, submit=True, now=NOON)
    b.submitted.clear()
    live.run(b, submit=True, now=NEXT_DAY)
    assert len(b.submitted) == 3
    assert json.loads(live.STATE_FILE.read_text())["last_rebalance_month"] == "2026-11"


def test_a_run_killed_mid_batch_cannot_send_again_that_day(monkeypatch):
    fake_market(monkeypatch)
    b = PaperSimBroker()
    send = b.submit_market_order

    def dies_on_the_second_order(o):
        if b.submitted:
            dead.setattr(live, "save_state", lambda state: None)  # a real kill never reaches the final save
            raise KeyboardInterrupt
        return send(o)

    b.submit_market_order = dies_on_the_second_order
    with monkeypatch.context() as dead, pytest.raises(KeyboardInterrupt):
        live.run(b, submit=True, now=NOON)
    again = PaperSimBroker()
    live.run(again, submit=True, now=NOON)
    assert again.submitted == []


def test_the_attempt_is_on_disk_before_the_first_order_is_sent(monkeypatch):
    fake_market(monkeypatch)
    b = PaperSimBroker()
    seen = []
    send = b.submit_market_order
    b.submit_market_order = (
        lambda o: seen.append(json.loads(live.STATE_FILE.read_text()).get("last_submit_day")) or send(o))
    live.run(b, submit=True, now=NOON)
    assert seen == ["2026-11-24"] * 3


def test_nothing_is_sent_if_the_attempt_cannot_be_recorded(monkeypatch):
    fake_market(monkeypatch)
    save = live.save_state

    def full_disk_once_recording(state):
        if state.get("last_submit_day"):
            raise OSError("disk full")
        save(state)

    monkeypatch.setattr(live, "save_state", full_disk_once_recording)
    b = PaperSimBroker()
    with pytest.raises(OSError):
        live.run(b, submit=True, now=NOON)
    assert b.submitted == []


def test_a_record_that_failed_to_save_does_not_use_up_the_day(monkeypatch):
    fake_market(monkeypatch)
    save, failed = live.save_state, []

    def fails_once_when_recording(state):
        if state.get("last_submit_day") and not failed:
            failed.append(True)
            raise OSError("disk full")
        save(state)

    monkeypatch.setattr(live, "save_state", fails_once_when_recording)
    b = PaperSimBroker()
    with pytest.raises(OSError):
        live.run(b, submit=True, now=NOON)
    live.run(b, submit=True, now=NOON)  # nothing went out, so the retry may
    assert len(b.submitted) == 3


def test_a_cutoff_before_the_first_order_does_not_use_up_the_day(monkeypatch):
    fake_market(monkeypatch)
    b = PaperSimBroker()
    b.can_submit_order = lambda: (False, "market closed")
    live.run(b, submit=True, now=NOON)
    b.can_submit_order = lambda: (True, "")
    live.run(b, submit=True, now=NOON)
    assert len(b.submitted) == 3


def test_a_dry_run_after_an_attempt_still_shows_the_plan(monkeypatch):
    fake_market(monkeypatch)
    b = rejecting("buy")
    live.run(b, submit=True, now=NOON)
    live.run(b, submit=False, now=NOON)
    assert events(live.LOG_DIR)[-2]["kind"] == "dry_run"


def test_an_earlier_attempt_does_not_block_a_liquidation(monkeypatch):
    fake_market(monkeypatch)
    live.STATE_FILE.write_text(json.dumps({**KILLED, "last_submit_day": "2026-11-24"}))
    b = PaperSimBroker(equity=60_000.0, positions={"A": 10.0})
    live.run(b, submit=True, now=NOON)
    assert [(o.symbol, o.side) for o in b.submitted] == [("A", "sell")]


def test_a_liquidation_can_be_sent_again_the_same_day(monkeypatch):
    fake_market(monkeypatch)
    live.STATE_FILE.write_text(json.dumps(KILLED))
    b = PaperSimBroker(equity=60_000.0, positions={"A": 10.0})
    live.run(b, submit=True, now=NOON)
    live.run(b, submit=True, now=NOON)
    assert [(o.symbol, o.side) for o in b.submitted] == [("A", "sell")] * 2
    assert json.loads(live.STATE_FILE.read_text()).get("last_submit_day") is None


def test_a_run_that_overlaps_another_is_refused(monkeypatch):
    fake_market(monkeypatch)
    slow, late = PaperSimBroker(), PaperSimBroker()
    codes = []

    def submit_run_starts_meanwhile(since):  # the slow run has already loaded its state
        with pytest.raises(SystemExit) as stopped:
            live.run(late, submit=True, now=NOON)
        codes.append(stopped.value.code)
        return []

    slow.orders_since = submit_run_starts_meanwhile
    live.run(slow, submit=False, now=NOON)
    assert codes == [1] and late.submitted == []
    assert any("another run" in m for m in alerts())
    live.run(late, submit=True, now=NOON)  # free again once the first has ended
    assert len(late.submitted) == 3


def test_reset_is_refused_while_a_run_is_going(monkeypatch):
    live.STATE_FILE.write_text(json.dumps(KILLED))
    monkeypatch.setattr(live, "AlpacaPaperBroker", lambda: PaperSimBroker(equity=70_000.0))
    monkeypatch.setattr("sys.argv", ["live.py", "--reset-kill-switch"])
    with live.only_run(live.STATE_FILE), pytest.raises(SystemExit):
        live.main()
    assert json.loads(live.STATE_FILE.read_text()) == KILLED


def test_kill_liquidates_even_if_the_lock_file_cannot_be_opened(monkeypatch):
    fake_market(monkeypatch)
    live.STATE_FILE.write_text(json.dumps(KILLED))
    live.STATE_FILE.with_suffix(".lock").mkdir()  # opening it now fails
    b = PaperSimBroker(equity=60_000.0, positions={"A": 10.0})
    live.run(b, submit=True, now=NOON)
    assert [(o.symbol, o.side) for o in b.submitted] == [("A", "sell")]
    assert any("could not lock" in m for m in alerts())
    assert json.loads(live.STATE_FILE.read_text())["kill"]["killed"] is True


@pytest.mark.parametrize("submit", [True, False])
def test_without_the_lock_a_healthy_account_sends_and_saves_nothing(monkeypatch, submit):
    fake_market(monkeypatch)
    live.STATE_FILE.write_text(json.dumps(KILLED))
    live.STATE_FILE.with_suffix(".lock").mkdir()
    b = PaperSimBroker(positions={"A": 10.0})
    with pytest.raises(SystemExit) as stopped:
        live.run(b, submit=submit, now=NOON)
    assert stopped.value.code == 1 and b.submitted == []
    assert json.loads(live.STATE_FILE.read_text()) == KILLED  # nothing to overwrite another run's records with
    assert any("without the lock" in m for m in alerts())


def test_reset_is_refused_without_the_lock(monkeypatch):
    live.STATE_FILE.write_text(json.dumps(KILLED))
    live.STATE_FILE.with_suffix(".lock").mkdir()
    monkeypatch.setattr(live, "AlpacaPaperBroker", lambda: PaperSimBroker(equity=70_000.0))
    monkeypatch.setattr("sys.argv", ["live.py", "--reset-kill-switch"])
    with pytest.raises(SystemExit):
        live.main()
    assert json.loads(live.STATE_FILE.read_text()) == KILLED


def test_a_failed_sell_sends_the_other_sells_but_no_buys(monkeypatch):
    fake_market(monkeypatch)
    # far above any target, so more than one of these is sold and there are buys too
    b = rejecting("sell", positions={"A": 1000.0, "B": 1000.0, "C": 1000.0, "D": 1000.0})
    live.run(b, submit=True, now=NOON)
    planned = [e["side"] for e in events(live.LOG_DIR) if e["kind"] == "planned_order"]
    assert planned.count("sell") > 1 and "buy" in planned  # the case under test
    assert [o.side for o in b.submitted] == ["sell"] * (planned.count("sell") - 1)
    assert any("a sell failed" in m and f"{planned.count('buy')} buy" in m for m in alerts())
    assert json.loads(live.STATE_FILE.read_text())["last_rebalance_month"] is None


# ---------- buys wait for the sells to fill ----------

class FakeTime:
    """live.py's timer: sleeping only moves it on, so a test of the wait takes no real time."""
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def timer(monkeypatch):
    fake = FakeTime()
    monkeypatch.setattr(live, "time", fake)
    return fake


def filling(*answers, **kwargs):
    """A broker that accepts every order. Lookups of the first sell give `answers` in turn, then the last one for
    good (an exception is raised); every other order is filled. `.calls` records sends and lookups in order."""
    b = PaperSimBroker(**kwargs)
    send, look, first, left = b.submit_market_order, b.order, [], list(answers)
    b.calls = []

    def submit(o):
        reply = send(o)
        if o.side == "sell" and not first:
            first.append(reply["id"])
        b.calls.append(("send", o.side))
        return reply

    def order(order_id):
        b.calls.append(("lookup", order_id))
        if order_id not in first:
            return look(order_id)
        answer = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(answer, Exception):
            raise answer
        return {**look(order_id), "status": answer}

    b.submit_market_order, b.order = submit, order
    return b


# far above any target, so these are sold and there are buys too
OVERWEIGHT = {"A": 1000.0, "B": 1000.0, "C": 1000.0, "D": 1000.0}
SELL = broker.OrderRequest("A", 5, "sell", "tm-a-sell")
BUY = broker.OrderRequest("B", 5, "buy", "tm-b-buy")


def planned_sides():
    return [e["side"] for e in events(live.LOG_DIR) if e["kind"] == "planned_order"]


@pytest.mark.parametrize("status", ["rejected", "expired", "canceled", "partially_filled", "accepted"])
def test_no_buys_when_an_accepted_sell_does_not_fill(monkeypatch, timer, status):
    fake_market(monkeypatch)
    b = filling(status, positions=OVERWEIGHT)
    live.run(b, submit=True, now=NOON)
    planned = planned_sides()
    assert planned.count("sell") > 1 and "buy" in planned  # the case under test
    assert [o.side for o in b.submitted] == ["sell"] * planned.count("sell")
    sold = b.submitted[0].symbol
    assert any(f"{sold} {status}" in m and f"{planned.count('buy')} buy" in m for m in alerts())
    assert json.loads(live.STATE_FILE.read_text())["last_rebalance_month"] is None
    live.run(b, submit=True, now=NOON)  # the sells may still be working: no second batch the same day
    assert len(b.submitted) == planned.count("sell")


def test_buys_go_out_once_every_sell_has_filled(monkeypatch, timer):
    fake_market(monkeypatch)
    b = filling("accepted", "partially_filled", "filled", positions=OVERWEIGHT)
    live.run(b, submit=True, now=NOON)
    planned = planned_sides()
    assert [o.side for o in b.submitted] == planned
    first_buy = b.calls.index(("send", "buy"))
    assert [c[0] for c in b.calls[:first_buy]].count("lookup") >= planned.count("sell") + 2
    assert "lookup" not in [c[0] for c in b.calls[first_buy:]]  # buys are not waited for
    assert timer.now > 0
    kinds = [e["kind"] for e in events(live.LOG_DIR)]
    assert kinds.index("waiting_for_sells") < kinds.index("sells_filled")  # the pause is announced, not silent
    assert json.loads(live.STATE_FILE.read_text())["last_rebalance_month"] == "2026-11"


def test_the_wait_for_a_pending_sell_gives_up_after_the_limit(timer):
    b = filling("accepted")
    assert live.submit_all(b, [SELL, BUY], True, wait_for_sells=True) is False
    assert b.submitted == [SELL]
    assert live.SELL_FILL_WAIT_SECONDS <= timer.now <= live.SELL_FILL_WAIT_SECONDS + live.SELL_POLL_SECONDS


def test_waiting_on_a_full_portfolio_of_sells_stays_within_the_request_limit(timer):
    lookups = []
    b = PaperSimBroker()
    look = b.order
    b.order = lambda order_id: lookups.append(order_id) or {**look(order_id), "status": "accepted"}
    sells = [broker.OrderRequest(f"S{i}", 1, "sell", f"tm-s{i}-sell") for i in range(8)]  # TOP_N positions
    live.submit_all(b, sells, True, wait_for_sells=True)
    per_minute = len(lookups) / (timer.now / 60)
    assert per_minute <= 120  # Alpaca allows 200 requests a minute; the rest of the run needs some too


def test_a_dead_sell_ends_the_wait_at_once(timer):
    b = filling("rejected")
    assert live.submit_all(b, [SELL, BUY], True, wait_for_sells=True) is False
    assert b.submitted == [SELL] and timer.now == 0


def test_a_dead_sell_ahead_of_a_pending_one_ends_the_wait_at_once(timer):
    b = PaperSimBroker()
    look = b.order
    b.order = lambda order_id: {**look(order_id), "status": "rejected" if order_id == "0" else "accepted"}
    live.submit_all(b, [SELL, broker.OrderRequest("C", 5, "sell", "tm-c-sell")], True, wait_for_sells=True)
    assert timer.now == 0


def looking_up(timer, status, lookup_seconds=0.0, sells=8):
    """A broker whose lookups all answer `status` and take `lookup_seconds`; returns it, the sell orders and the
    time each lookup started."""
    b = PaperSimBroker()
    look, started = b.order, []

    def order(order_id):
        started.append(timer.now)
        timer.now += lookup_seconds
        return {**look(order_id), "status": status}

    b.order = order
    return b, [broker.OrderRequest(f"S{i}", 1, "sell", f"tm-s{i}-sell") for i in range(sells)], started


def test_no_sell_is_looked_up_after_a_dead_one(timer):
    b, sells, started = looking_up(timer, "rejected")
    live.submit_all(b, sells, True, wait_for_sells=True)
    assert len(started) == 1


def test_slow_lookups_do_not_run_past_the_wait_limit(timer):
    b, sells, started = looking_up(timer, "accepted", lookup_seconds=20)  # 20 s is the request timeout
    assert live.submit_all(b, [*sells, BUY], True, wait_for_sells=True) is False
    assert max(started) < live.SELL_FILL_WAIT_SECONDS + live.SELL_POLL_SECONDS
    assert any("S7 not looked up" in m for m in alerts())  # said as unknown, not as unfilled at the broker
    assert b.submitted == sells


def test_a_sell_that_fills_during_the_last_pause_is_seen(timer):
    def oversleep(seconds):  # a real sleep returns a little late, so the last look lands just past the limit
        timer.now += seconds + 0.1

    timer.sleep = oversleep
    b = PaperSimBroker()
    look = b.order
    b.order = lambda order_id: {**look(order_id),
                                "status": "filled" if timer.now >= live.SELL_FILL_WAIT_SECONDS else "accepted"}
    assert live.submit_all(b, [SELL, BUY], True, wait_for_sells=True) is True
    assert b.submitted == [SELL, BUY]


def test_sells_only_with_a_refused_sell_is_not_done_even_if_the_others_fill(timer):
    b = PaperSimBroker()
    send = b.submit_market_order

    def submit(o):
        if o.symbol == "A":
            raise RuntimeError("refused")
        return send(o)

    b.submit_market_order = submit
    sells = [SELL, broker.OrderRequest("C", 5, "sell", "tm-c-sell")]
    assert live.submit_all(b, sells, True, wait_for_sells=True) is False


def test_no_buys_when_a_sell_cannot_be_looked_up(timer):
    b = filling(TimeoutError("no answer"))
    assert live.submit_all(b, [SELL, BUY], True, wait_for_sells=True) is False
    assert b.submitted == [SELL]
    assert any("no answer" in m for m in alerts())


def test_one_failed_lookup_does_not_stop_the_buys(timer):
    b = filling(TimeoutError("no answer"), "filled")
    assert live.submit_all(b, [SELL, BUY], True, wait_for_sells=True) is True
    assert b.submitted == [SELL, BUY]


def test_a_failed_lookup_is_logged_once_even_when_a_retry_works(timer):
    b = filling(TimeoutError("no answer"), TimeoutError("no answer"), "filled")
    assert live.submit_all(b, [SELL, BUY], True, wait_for_sells=True) is True
    errors = [e for e in events(live.LOG_DIR) if e["kind"] == "error"]
    assert [(e["where"], e["symbol"]) for e in errors] == [("order_lookup", "A")]


def test_stopping_the_run_during_the_wait_is_alerted(timer):
    def ctrl_c(seconds):
        raise KeyboardInterrupt

    timer.sleep = ctrl_c
    b = filling("accepted")
    with pytest.raises(KeyboardInterrupt):
        live.submit_all(b, [SELL, BUY], True, wait_for_sells=True)
    assert b.submitted == [SELL]
    assert any("wait for sells interrupted (KeyboardInterrupt): 1 buy order(s) not sent" in m for m in alerts())


def test_a_rebalance_of_sells_only_is_not_done_until_they_fill(timer):
    b = filling("expired")
    assert live.submit_all(b, [SELL], True, wait_for_sells=True) is False
    assert any("A expired" in m for m in alerts())
    assert live.submit_all(filling("filled"), [SELL], True, wait_for_sells=True) is True


def test_the_cutoff_is_checked_after_the_wait_not_before_it(timer):
    b = filling("accepted", "filled")
    b.can_submit_order = lambda allow_early=False: (timer.now == 0, "only 14 min to close")
    assert live.submit_all(b, [SELL, BUY], True, wait_for_sells=True) is False
    assert b.submitted == [SELL]


def test_the_date_is_checked_after_the_wait_not_before_it(timer):
    b = filling("accepted", "filled")
    new_day = lambda: timer.now > 0  # New York reaches the next day while the run waits
    assert live.submit_all(b, [SELL, BUY], True, date_changed=new_day, wait_for_sells=True) is False
    assert b.submitted == [SELL]


def test_a_liquidation_does_not_wait_for_fills(monkeypatch, timer):
    fake_market(monkeypatch)
    b = filling("accepted", equity=100_000.0, positions={"A": 10.0})
    live.run(b, submit=True, now=datetime(2026, 11, 23, 12, 0, tzinfo=live.ET))  # sets peak 100k
    b._equity = 70_000.0
    b.calls.clear()
    live.run(b, submit=True, now=NOON)
    assert b.calls == [("send", "sell")]


# ---------- a run that resumes on another day ----------

def moving_clock(monkeypatch):
    """live.py's clock, standing at NOON until a test sets `.moment`. It honours the time zone asked for; asked
    without one, it is a machine far east of New York, so code using its own date or UTC gets a different day."""
    class Clock(datetime):
        moment = NOON

        @classmethod
        def now(cls, tz=None):
            if tz:
                return cls.moment.astimezone(tz)
            return cls.moment.astimezone(ZoneInfo("Pacific/Kiritimati")).replace(tzinfo=None)

    monkeypatch.setattr(live, "datetime", Clock)
    return Clock


@pytest.mark.parametrize("sent", [0, 1])  # the date changes before the first order, or after it
def test_no_rebalance_order_goes_once_the_new_york_date_changes(monkeypatch, sent):
    fake_market(monkeypatch)
    clock = moving_clock(monkeypatch)
    b = PaperSimBroker()

    def market_open_on_waking():  # the machine slept and the run resumes the next day, in market hours
        if len(b.submitted) == sent:
            clock.moment = NEXT_DAY
        return True, ""

    b.can_submit_order = market_open_on_waking
    live.run(b, submit=True)
    assert len(b.submitted) == sent
    assert any("date changed" in m and f"{sent} of 3" in m for m in alerts())
    state = json.loads(live.STATE_FILE.read_text())
    assert state["last_rebalance_month"] is None
    assert state["last_submit_day"] == ("2026-11-24" if sent else None)


def test_a_later_time_the_same_new_york_day_still_sends(monkeypatch):
    fake_market(monkeypatch)
    clock = moving_clock(monkeypatch)
    b = PaperSimBroker()
    evening = NOON.replace(hour=20)  # already the next day in UTC
    b.can_submit_order = lambda: (setattr(clock, "moment", evening) or True, "")
    live.run(b, submit=True)
    assert len(b.submitted) == 3
    assert json.loads(live.STATE_FILE.read_text())["last_submit_day"] == "2026-11-24"


def test_a_liquidation_still_goes_after_the_date_changes(monkeypatch):
    fake_market(monkeypatch)
    clock = moving_clock(monkeypatch)
    live.STATE_FILE.write_text(json.dumps(KILLED))
    b = PaperSimBroker(equity=60_000.0, positions={"A": 10.0})
    b.can_submit_order = lambda allow_early=False: (setattr(clock, "moment", NEXT_DAY) or True, "")
    live.run(b, submit=True)
    assert [(o.symbol, o.side) for o in b.submitted] == [("A", "sell")]


# ---------- what the lock must keep out ----------

def test_a_busy_lock_blocks_even_a_liquidation(monkeypatch):
    fake_market(monkeypatch)
    live.STATE_FILE.write_text(json.dumps(KILLED))
    b = PaperSimBroker(equity=60_000.0, positions={"A": 10.0})
    with live.only_run(live.STATE_FILE), pytest.raises(SystemExit) as stopped:
        live.run(b, submit=True, now=NOON)
    assert stopped.value.code == 1 and b.submitted == []
    assert json.loads(live.STATE_FILE.read_text()) == KILLED


def test_without_the_lock_a_later_run_that_day_sends_nothing(monkeypatch):
    fake_market(monkeypatch)
    checked = {**KILLED, "last_kill_check": "2026-11-24"}  # an earlier run today already did the kill check
    live.STATE_FILE.write_text(json.dumps(checked))
    live.STATE_FILE.with_suffix(".lock").mkdir()
    b = PaperSimBroker()
    with pytest.raises(SystemExit):
        live.run(b, submit=True, now=NOON)
    assert b.submitted == []
    assert json.loads(live.STATE_FILE.read_text()) == checked


def test_without_the_lock_the_submit_run_after_a_dry_run_still_liquidates(monkeypatch):
    fake_market(monkeypatch)
    live.STATE_FILE.write_text(json.dumps(KILLED))
    live.STATE_FILE.with_suffix(".lock").mkdir()
    b = PaperSimBroker(equity=60_000.0, positions={"A": 10.0})
    live.run(b, submit=False, now=NOON)  # fires the kill switch and does today's kill check
    assert b.submitted == []
    live.run(b, submit=True, now=NOON)
    assert [(o.symbol, o.side) for o in b.submitted] == [("A", "sell")]


def test_a_failing_lock_call_counts_as_unlocked(monkeypatch):
    fake_market(monkeypatch)

    def no_locks(*args):
        raise OSError(errno.ENOLCK, "no locks available")

    monkeypatch.setattr(live.fcntl, "flock", no_locks)
    healthy = PaperSimBroker()
    with pytest.raises(SystemExit):
        live.run(healthy, submit=True, now=NOON)
    assert healthy.submitted == []
    live.STATE_FILE.write_text(json.dumps(KILLED))
    killed = PaperSimBroker(equity=60_000.0, positions={"A": 10.0})
    live.run(killed, submit=True, now=NOON)
    assert [(o.symbol, o.side) for o in killed.submitted] == [("A", "sell")]


def test_without_the_lock_the_kill_is_on_disk_before_the_sale(monkeypatch):
    fake_market(monkeypatch)
    live.STATE_FILE.write_text(json.dumps(KILLED))
    live.STATE_FILE.with_suffix(".lock").mkdir()
    b = PaperSimBroker(equity=60_000.0, positions={"A": 10.0})
    seen, send = [], b.submit_market_order
    b.submit_market_order = (
        lambda o: seen.append(json.loads(live.STATE_FILE.read_text())["kill"]["killed"]) or send(o))
    live.run(b, submit=True, now=NOON)
    assert seen == [True]


def test_reset_holds_the_lock_while_it_saves(monkeypatch):
    live.STATE_FILE.write_text(KILLED_STATE)
    save, was_locked = live.save_state, []

    def save_while_another_tries_to_run(state):
        try:
            with live.only_run(live.STATE_FILE):
                was_locked.append(False)
        except SystemExit:
            was_locked.append(True)
        save(state)

    monkeypatch.setattr(live, "save_state", save_while_another_tries_to_run)
    monkeypatch.setattr(live, "AlpacaPaperBroker", lambda: PaperSimBroker(equity=70_000.0))
    monkeypatch.setattr("sys.argv", ["live.py", "--reset-kill-switch"])
    live.main()
    assert was_locked == [True]


# ---------- reset only after a kill, and a state file that can be trusted ----------

def reset_by_hand(monkeypatch):
    monkeypatch.setattr(live, "AlpacaPaperBroker", lambda: PaperSimBroker(equity=90_000.0))
    monkeypatch.setattr("sys.argv", ["live.py", "--reset-kill-switch"])
    live.main()


def saved_state():
    return live.STATE_FILE.read_bytes() if live.STATE_FILE.exists() else None


@pytest.mark.parametrize("saved", [json.dumps(KILLED), None], ids=["not fired", "no state file"])
def test_reset_is_refused_when_the_switch_has_not_fired(monkeypatch, saved):
    if saved:
        live.STATE_FILE.write_text(saved)
    before = saved_state()
    with pytest.raises(SystemExit) as exc:
        reset_by_hand(monkeypatch)
    assert exc.value.code == 1 and saved_state() == before  # a lower peak would delay the stop
    assert any("has not fired" in m for m in alerts())
    assert "manual_reset" not in [e["kind"] for e in events(live.LOG_DIR)]  # compare.py replays these


def kill_state(**kill):
    return json.dumps({"logged_orders": [], "kill": {"peak": 1.0, "killed": False, "days_killed": 0, **kill}}).encode()


def with_field(**field):
    return json.dumps({"logged_orders": [], "kill": None, **field}).encode()


DAMAGED = {
    "empty": b"", "half a file": b'{"kill": ', "not text": b"\xff\xfe", "no keys": b"{}", "a list": b"[]",
    "null": b"null", "no kill": b'{"logged_orders": []}', "no order record": b'{"kill": null}',
    "order record not a list": b'{"kill": null, "logged_orders": {}}',
    "kill without peak": b'{"logged_orders": [], "kill": {"killed": true, "days_killed": 1}}',
    "peak as text": kill_state(peak="100000"), "peak NaN": kill_state(peak=float("nan")),
    "killed as text": kill_state(killed="false"), "days as text": kill_state(days_killed="0"),
    "peak -inf": kill_state(peak=float("-inf")), "peak too large": kill_state(peak=10**400),
    "peak true": kill_state(peak=True), "days true": kill_state(days_killed=True),
    "peak past 64 bits": kill_state(peak=2**64),  # finite, but KillSwitch.update cannot take it
    # a number never equals the recorded text, so a second batch would go out
    "submit day as number": with_field(last_submit_day=20261124),
    "rebalance month as number": with_field(last_rebalance_month=202611),
    # the two are saved together, so the kill switch was removed: going on would forget a halt
    "check date but no kill switch": with_field(last_kill_check="2026-11-24"),
}


@pytest.mark.parametrize("damaged", DAMAGED.values(), ids=DAMAGED.keys())
def test_damaged_state_file_stops_the_run_and_is_left_alone(monkeypatch, damaged):
    fake_market(monkeypatch)
    live.STATE_FILE.write_bytes(damaged)
    b = PaperSimBroker(positions={"A": 10.0})
    with pytest.raises(SystemExit) as exc:
        live.run(b, submit=True, now=NOON)
    assert exc.value.code == 1 and b.submitted == [] and saved_state() == damaged
    assert any("damaged state file" in m and "NOT being liquidated" in m for m in alerts())


def test_a_killed_account_with_a_peak_past_64_bits_is_still_liquidated(monkeypatch):
    fake_market(monkeypatch)
    live.STATE_FILE.write_bytes(kill_state(peak=2**64, killed=True))
    b = PaperSimBroker(positions={"A": 10.0})
    live.run(b, submit=True, now=NOON)
    assert [(o.symbol, o.side) for o in b.submitted] == [("A", "sell")]


def test_unreadable_state_file_stops_the_run(monkeypatch):
    fake_market(monkeypatch)
    live.STATE_FILE.mkdir()  # exists, cannot be read
    b = PaperSimBroker()
    with pytest.raises(SystemExit):
        live.run(b, submit=True, now=NOON)
    assert b.submitted == [] and any("damaged state file" in m for m in alerts())


def test_reset_is_refused_on_a_damaged_state_file(monkeypatch):
    live.STATE_FILE.write_bytes(b"{}")
    with pytest.raises(SystemExit):
        reset_by_hand(monkeypatch)
    assert saved_state() == b"{}" and any("damaged state file" in m for m in alerts())


def test_missing_state_file_warns_once_and_the_run_goes_on(monkeypatch):
    fake_market(monkeypatch)
    live.run(PaperSimBroker(), submit=False, now=NOON)
    assert "dry_run" in [e["kind"] for e in events(live.LOG_DIR)]
    live.run(PaperSimBroker(), submit=False, now=NOON)  # the first run saved one
    assert sum("no state file" in m for m in alerts()) == 1
    assert not any("no saved kill switch" in m for m in alerts())  # one alert is enough


def test_a_state_file_without_a_kill_switch_warns_once(monkeypatch):
    fake_market(monkeypatch)
    live.STATE_FILE.write_text(json.dumps({**KILLED, "kill": None}))
    live.run(PaperSimBroker(), submit=False, now=NOON)
    live.run(PaperSimBroker(), submit=False, now=NOON)  # the first run saved one
    assert sum("no saved kill switch" in m for m in alerts()) == 1


def test_a_run_without_a_saved_kill_switch_saves_one_and_the_month_record(monkeypatch):
    fake_market(monkeypatch)
    live.STATE_FILE.write_text(json.dumps({**KILLED, "kill": None}))
    live.run(PaperSimBroker(), submit=True, now=NOON)
    state = json.loads(live.STATE_FILE.read_text())
    assert state["kill"] == {"peak": 100_000.0, "killed": False, "days_killed": 0}
    assert state["last_rebalance_month"] == "2026-11"  # lost before: the batch could go out again


@pytest.mark.parametrize("held", [{"QQQ": 1.0}, None], ids=["wrong-account guard", "broker down"])
def test_a_run_that_aborts_early_does_not_create_a_state_file(monkeypatch, held):
    fake_market(monkeypatch)
    b = PaperSimBroker(positions=held or {})

    def down():
        raise ConnectionError("down")

    if held is None:
        monkeypatch.setattr(b, "positions", down)
        with pytest.raises(ConnectionError):
            live.run(b, submit=False, now=NOON)
    else:
        live.run(b, submit=False, now=NOON)
    assert not live.STATE_FILE.exists()  # a blank file would silence the missing-file alert next run
