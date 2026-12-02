import json

import pandas as pd
import pytest

import compare


def _account(ts, last_bar, equity):
    return {"ts": ts, "kind": "account", "last_bar": last_bar, "last_close_equity": equity}


def _run(ts, mode="submit"):
    return {"ts": ts, "kind": "run_start", "mode": mode}


def _reset(ts):
    return {"ts": ts, "kind": "manual_reset", "new_peak": 1.0}


def _applied(events):
    return [applies for _, applies in compare.reset_days(events)]


SESSIONS = pd.bdate_range("2026-11-30", "2026-12-04")


def test_read_events_and_live_equity(tmp_path):
    lines = [
        _account("2026-12-02T15:00:00+00:00", "2026-12-01", 100000.0),
        _account("2026-12-03T15:00:00+00:00", "2026-12-02", 101000.0),
        _account("2026-12-03T16:00:00+00:00", "2026-12-02", 101000.0),  # second run same day
    ]
    (tmp_path / "2026-12-03.jsonl").write_text("\n".join(json.dumps(l) for l in lines) + "\n")
    eq = compare.live_equity(compare.read_events(tmp_path), SESSIONS)
    assert eq.to_dict() == {pd.Timestamp("2026-12-01"): 100000.0, pd.Timestamp("2026-12-02"): 101000.0}


def test_live_equity_late_download_does_not_overwrite_the_earlier_day():
    events = [_account("2026-12-02T15:00:00+00:00", "2026-12-01", 100000.0),
              _account("2026-12-03T15:00:00+00:00", "2026-12-01", 101000.0)]  # 12-02 bar not delivered yet
    eq = compare.live_equity(events, SESSIONS)
    assert eq.to_dict() == {pd.Timestamp("2026-12-01"): 100000.0, pd.Timestamp("2026-12-02"): 101000.0}


def test_live_equity_skips_weekend_and_holiday_runs():
    sessions = pd.to_datetime(["2026-11-25", "2026-11-27", "2026-11-30"])
    events = [_account("2026-11-27T15:00:00+00:00", "2026-11-25", 100000.0),
              _account("2026-11-26T15:00:00+00:00", "2026-11-25", 1.0),   # Thanksgiving
              _account("2026-11-28T15:00:00+00:00", "2026-11-27", 2.0)]   # Saturday
    assert compare.live_equity(events, sessions).to_dict() == {pd.Timestamp("2026-11-25"): 100000.0}


def test_fill_slippage_sign_buy_and_sell():
    close = pd.DataFrame({"A": [100.0], "B": [50.0]}, index=pd.to_datetime(["2026-12-01"]))
    events = [
        {"kind": "fill", "client_order_id": "tm-20261201-A-buy", "symbol": "A", "side": "buy",
         "filled_qty": 10, "filled_avg_price": 100.10},
        {"kind": "fill", "client_order_id": "tm-20261201-B-sell", "symbol": "B", "side": "sell",
         "filled_qty": 5, "filled_avg_price": 49.95},
        {"kind": "order_final", "client_order_id": "tm-20261201-C-buy"},
    ]
    s = compare.fill_slippage(events, close).set_index("symbol")["slippage_bps"]
    assert s["A"] == pytest.approx(10.0)   # paid 10 bps above close
    assert s["B"] == pytest.approx(10.0)   # sold 10 bps below close: also a cost
    assert len(s) == 2


def test_trade_date_from_order_id_with_kill_suffix():
    assert compare.trade_date("tm-20261201-MU-kill") == pd.Timestamp("2026-12-01")


def _bench(values, start="2026-01-01"):
    return pd.Series(values, index=pd.bdate_range(start, periods=len(values)), dtype=float)


def test_shadow_trend_equity_buys_at_close_after_signal_and_takes_next_day_move():
    # flat 100 for 60 days, -50% on day 50, a further -20% on day 51 (window 30: below the average from day 50)
    px = _bench([100.0] * 50 + [50.0] + [40.0] * 9)
    start = px.index[35]
    eq = compare.shadow_trend_equity(px, start, 100_000.0, window=30, target_weight=0.98, cost_rate=0.001)
    cost_in = 100_000.0 * (1 - 0.98 * 0.001)
    assert eq.iloc[0] == pytest.approx(cost_in)                      # bought at the close of `start`
    assert eq.loc[px.index[49]] == pytest.approx(cost_in)            # flat until the crash
    crash = cost_in * (1 - 0.98 * 0.5)                               # day 50: invested through the -50%
    assert eq.loc[px.index[50]] == pytest.approx(crash)
    # signal fired at close 50, the sell fills at close 51: day 51's -20% is still taken, then the exit costs
    w = 0.98 * 0.5 / (1 - 0.98 * 0.5)                                # QQQ share of equity after the crash
    after = crash * (1 + w * (-0.2))
    w2 = w * 0.8 / (1 + w * -0.2)
    assert eq.loc[px.index[51]] == pytest.approx(after * (1 - w2 * 0.001))
    assert eq.iloc[-1] == pytest.approx(eq.loc[px.index[51]])        # in cash afterwards


def test_shadow_trend_equity_stays_invested_without_churn():
    px = _bench([100.0 * 1.001 ** i for i in range(120)])
    start = px.index[40]
    eq = compare.shadow_trend_equity(px, start, 100_000.0, window=30, target_weight=0.98, cost_rate=0.001)
    # one buy only (no re-trading while the state is unchanged): 2% cash plus 98% riding with QQQ
    v0 = 100_000.0 * (1 - 0.98 * 0.001)
    expected = 0.02 * v0 + 0.98 * v0 * px.iloc[-1] / px.loc[start]
    assert eq.iloc[-1] == pytest.approx(expected)


def test_head_to_head_rebases_to_first_common_date():
    a = pd.Series([100.0, 110.0, 99.0], index=pd.bdate_range("2026-12-01", periods=3))
    b = pd.Series([200.0, 210.0], index=pd.bdate_range("2026-12-02", periods=2))
    out = compare.head_to_head(a, b, ("a", "b"))
    assert out.attrs["start"] == pd.Timestamp("2026-12-02")
    assert out.loc["a", "return"] == pytest.approx(99.0 / 110.0 - 1)
    assert out.loc["b", "return"] == pytest.approx(0.05)
    assert out.loc["a", "max drawdown"] == pytest.approx(99.0 / 110.0 - 1)


def _order(kind, cid, filled, price, status):
    return {"ts": "2026-12-02T15:00:00+00:00", "kind": kind, "client_order_id": cid, "symbol": cid.split("-")[2],
            "side": "buy", "filled_qty": filled, "filled_avg_price": price, "status": status}


def test_partly_filled_orders_count_as_executions():
    events = [_order("order_final", "tm-20261201-A-buy", 4.0, 101.0, "canceled"),
              _order("order_final", "tm-20261201-B-buy", 0.0, None, "rejected"),
              _order("fill", "tm-20261202-C-buy", 5.0, 10.0, "filled")]
    done = compare.executions(events)
    assert [e["symbol"] for e in done] == ["A", "C"]
    close = pd.DataFrame({"A": [100.0], "C": [10.0]}, index=pd.to_datetime(["2026-12-01"]))
    slip = compare.fill_slippage(events, close)
    assert slip.set_index("symbol").loc["A", "slippage_bps"] == pytest.approx(100.0)


def _write(tmp_path, events):
    (tmp_path / "log.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")


def _no_slippage_download(monkeypatch):
    monkeypatch.setattr(compare, "load_raw_closes", lambda symbols, start: pd.DataFrame())


def test_report_starts_at_a_partial_fill_and_returns_equity_from_the_close_before(tmp_path, monkeypatch, capsys):
    _no_slippage_download(monkeypatch)
    _write(tmp_path, [_account("2026-11-30T15:00:00+00:00", "2026-11-27", 90000.0),  # dry run, before trading
                      _account("2026-12-01T15:00:00+00:00", "2026-11-30", 100000.0),
                      _account("2026-12-02T15:00:00+00:00", "2026-12-01", 100500.0),
                      _order("order_final", "tm-20261201-A-buy", 4.0, 101.0, "expired")])
    seen = {}

    def shadow(start, init, resets):
        seen.update(start=start, init=init)
        return pd.Series({pd.Timestamp("2026-12-01"): 100400.0})

    sessions = pd.bdate_range("2026-11-26", "2026-12-04")
    eq = compare.report_strategy("X", tmp_path, shadow, "cmd", sessions)
    assert seen == {"start": pd.Timestamp("2026-12-01"), "init": 100000.0}
    assert list(eq.index) == list(pd.to_datetime(["2026-11-30", "2026-12-01"]))


def test_report_says_so_when_the_backtest_has_no_overlapping_day(tmp_path, monkeypatch, capsys):
    _no_slippage_download(monkeypatch)
    _write(tmp_path, [_account("2026-12-01T15:00:00+00:00", "2026-11-30", 100000.0),
                      _order("fill", "tm-20261201-A-buy", 4.0, 101.0, "filled")])
    compare.report_strategy("X", tmp_path, lambda *a: pd.Series(dtype=float), "cmd", SESSIONS)
    assert "no day to compare yet" in capsys.readouterr().out


def test_report_passes_manual_resets_to_the_shadow(tmp_path, monkeypatch):
    _no_slippage_download(monkeypatch)
    _write(tmp_path, [_account("2026-12-01T15:00:00+00:00", "2026-11-30", 100000.0),
                      _order("fill", "tm-20261201-A-buy", 4.0, 101.0, "filled"),
                      _reset("2026-12-04T01:00:00+00:00"), _run("2026-12-04T20:30:00+00:00")])
    seen = []
    compare.report_strategy("X", tmp_path, lambda s, i, resets: seen.extend(resets) or pd.Series(dtype=float),
                            "cmd", SESSIONS)
    assert seen == [(pd.Timestamp("2026-12-03"), pd.Timestamp("2026-12-04"))]  # logged 20:00 New York


def _crash():
    # up for 60 days, -30% on day 50 (kill), then back far above the average from day 52
    return _bench([100.0] * 50 + [70.0, 70.0] + [130.0 + i for i in range(8)])


def test_shadow_trend_kill_switch_sells_at_the_next_close_and_stays_out():
    px = _crash()
    eq = compare.shadow_trend_equity(px, px.index[35], 100_000.0, window=30, target_weight=0.98, cost_rate=0.0)
    after_sale = 100_000.0 * (1 - 0.98 * 0.3)
    assert eq.iloc[-1] == pytest.approx(after_sale)  # never re-enters despite QQQ above its average


def test_shadow_trend_replays_a_manual_reset():
    px = _crash()
    eq = compare.shadow_trend_equity(px, px.index[35], 100_000.0, window=30, target_weight=0.98, cost_rate=0.001,
                                     resets=[(px.index[55], px.index[55])])
    flat = eq.loc[px.index[54]]
    assert eq.loc[px.index[55]] == pytest.approx(flat * (1 - 0.98 * 0.001))  # bought back on the reset day


def test_shadow_trend_late_replayed_reset_can_kill_again():
    px = _bench([100.0] * 50 + [70.0, 50.0] + [130.0 + i for i in range(8)])
    eq = compare.shadow_trend_equity(px, px.index[35], 100_000.0, window=30, target_weight=0.98, cost_rate=0.0,
                                     resets=[(px.index[51], px.index[52])])
    assert eq.iloc[-1] == pytest.approx(eq.loc[px.index[51]])  # stays in cash, as the runner would


def test_shadow_trend_is_empty_when_prices_end_before_the_first_trade():
    px = _bench([100.0] * 40)
    assert compare.shadow_trend_equity(px, px.index[-1] + pd.Timedelta(days=3), 1.0, window=30).empty


def _universe(monkeypatch, dates):
    """Eight rising stocks; returns a rising benchmark on the same days."""
    close = pd.DataFrame({s: [100.0 + i * (n + 1) / 10 for i in range(len(dates))]
                          for n, s in enumerate("ABCDEFGH")}, index=dates)
    monkeypatch.setattr(compare, "load_universe", lambda kind, refresh=False: (close, None))
    monkeypatch.setattr(compare, "unpriced_members", lambda days: [])
    return close["A"]


def test_shadow_momentum_is_empty_when_prices_end_before_the_first_trade(monkeypatch):
    bench = _universe(monkeypatch, pd.bdate_range("2025-01-01", "2026-11-30"))
    assert compare.shadow_equity(bench, pd.Timestamp("2026-12-01"), 100_000.0).empty


def test_shadow_momentum_without_a_prior_month_fails_with_a_message(monkeypatch):
    bench = _universe(monkeypatch, pd.bdate_range("2026-12-01", "2026-12-04"))
    with pytest.raises(ValueError, match="no price data before"):
        compare.shadow_equity(bench, pd.Timestamp("2026-12-01"), 100_000.0)


def test_shadow_momentum_fails_on_an_empty_stock_download(monkeypatch):
    bench = _universe(monkeypatch, pd.DatetimeIndex([]))
    with pytest.raises(ValueError, match="stock download is empty"):
        compare.shadow_equity(bench, pd.Timestamp("2026-12-01"), 100_000.0)


def test_shadow_momentum_fails_when_the_first_signal_cannot_be_computed(monkeypatch):
    bench = _universe(monkeypatch, pd.bdate_range("2026-09-01", "2026-12-04"))  # too short for 252 days
    with pytest.raises(ValueError, match="no momentum signal"):
        compare.shadow_equity(bench, pd.Timestamp("2026-12-01"), 100_000.0)


def test_shadow_momentum_starts_at_the_first_trade_with_the_previous_month_end_picks(monkeypatch, capsys):
    bench = _universe(monkeypatch, pd.bdate_range("2025-01-01", "2026-12-04"))
    monkeypatch.setattr(compare, "unpriced_members", lambda days: ["ZZZ"])
    start = pd.Timestamp("2026-12-02")
    eq = compare.shadow_equity(bench, start, 100_000.0)
    assert eq.index[0] == start
    invested = 8 * 0.125  # top 8 equal weight, under every cap
    assert eq.iloc[0] == pytest.approx(100_000.0 * (1 - invested * (compare.FEES + compare.SLIPPAGE)))
    assert eq.iloc[-1] > eq.iloc[0]
    assert "ZZZ" in capsys.readouterr().out  # a gap in the download is announced


def test_shadow_momentum_uses_the_sell_off_rule_from_the_given_benchmark(monkeypatch):
    bench = _universe(monkeypatch, pd.bdate_range("2025-01-01", "2026-12-04"))
    falling = pd.Series(range(len(bench), 0, -1), index=bench.index, dtype=float)
    eq = compare.shadow_equity(falling, pd.Timestamp("2026-12-02"), 100_000.0)
    assert eq.iloc[0] == pytest.approx(100_000.0 * (1 - 0.5 * (compare.FEES + compare.SLIPPAGE)))


def test_shadow_trend_is_empty_when_the_first_trade_day_is_missing():
    px = _bench([100.0] * 40)
    assert compare.shadow_trend_equity(px.drop(px.index[35]), px.index[35], 1.0, window=30).empty


def test_executions_keep_one_event_per_order():
    twice = [_order("order_final", "tm-20261201-A-buy", 4.0, 101.0, "canceled")] * 2
    assert len(compare.executions(twice)) == 1


def test_raw_report_names_submitted_orders_without_an_outcome(tmp_path, monkeypatch, capsys):
    _no_slippage_download(monkeypatch)
    _write(tmp_path, [{"ts": "2026-12-01T15:00:00+00:00", "kind": "order_submitted",
                       "client_order_id": "tm-20261201-A-buy"}])
    assert compare.report_strategy("X", tmp_path, None, "cmd", SESSIONS) is None
    out = capsys.readouterr().out
    assert "1 submitted order(s) with no logged outcome" in out and str(tmp_path) in out


def test_report_does_not_compare_without_equity_from_before_the_first_trade(tmp_path, monkeypatch, capsys):
    _no_slippage_download(monkeypatch)
    _write(tmp_path, [_account("2026-12-02T15:00:00+00:00", "2026-12-01", 100500.0),
                      _order("fill", "tm-20261201-A-buy", 4.0, 101.0, "filled")])
    assert compare.report_strategy("X", tmp_path, None, "cmd", SESSIONS) is None
    out = capsys.readouterr().out
    assert "no equity logged before 2026-12-01" in out
    assert "have no close" in out  # slippage is still reported


@pytest.mark.parametrize("account", [[], [_account("2026-12-05T15:00:00+00:00", "2026-12-04", 1.0)]],
                         ids=["no account event", "weekend run only"])
def test_report_with_fills_but_no_usable_equity_still_reports_slippage(account, tmp_path, monkeypatch, capsys):
    _no_slippage_download(monkeypatch)
    _write(tmp_path, [*account, _order("fill", "tm-20261201-A-buy", 4.0, 101.0, "filled")])
    assert compare.report_strategy("X", tmp_path, None, "cmd", SESSIONS) is None
    out = capsys.readouterr().out
    assert "no equity logged before 2026-12-01" in out and "have no close" in out


def test_report_names_weekday_runs_missing_from_the_benchmark_download(tmp_path, monkeypatch, capsys):
    _no_slippage_download(monkeypatch)
    _write(tmp_path, [_account("2026-12-01T15:00:00+00:00", "2026-11-30", 1.0),
                      _account("2026-12-02T15:00:00+00:00", "2026-12-01", 2.0),   # 12-02 missing from QQQ
                      _account("2026-12-05T15:00:00+00:00", "2026-12-04", 3.0),   # Saturday: expected, not named
                      _order("fill", "tm-20261201-A-buy", 4.0, 101.0, "filled")])
    compare.report_strategy("X", tmp_path, lambda *a: pd.Series(dtype=float), "cmd",
                            SESSIONS.drop(pd.Timestamp("2026-12-02")))
    line = next(l for l in capsys.readouterr().out.splitlines() if l.startswith("Equity ignored"))
    assert "2026-12-02" in line and "2026-12-05" not in line


@pytest.mark.parametrize("later, expected", [
    ([_run("2026-12-02T20:44:00+00:00")], ["2026-12-02"]),                      # 15:44 New York: can still order
    ([_run("2026-12-02T20:46:00+00:00"), _run("2026-12-03T20:30:00+00:00")], ["2026-12-03"]),  # past the cutoff
    ([_run("2026-12-02T20:30:00+00:00", mode="dry_run"), _run("2026-12-03T20:30:00+00:00")], ["2026-12-03"]),
    ([_run("2026-12-05T20:30:00+00:00"), _run("2026-12-07T20:30:00+00:00")], ["2026-12-07"]),  # Saturday
    ([], []),                                                                   # no run has acted on it yet
    ([_run("2026-12-03T13:00:00+00:00"), _run("2026-12-04T19:30:00+00:00"), _run("2026-12-07T20:30:00+00:00")], ["2026-12-07"]),  # 08:00 closed, 14:30 too early
    ([_run("2026-12-04T20:30:00+00:00"), _run("2026-12-03T20:30:00+00:00")], ["2026-12-03"]),  # the first one
], ids=["before the cutoff", "after the cutoff", "dry run", "weekend", "no later run", "before the window",
        "earliest of several"])
def test_a_reset_applies_from_the_first_submit_run_that_can_act_on_it(later, expected):
    events = [_run("2026-12-02T20:00:00+00:00"), _reset("2026-12-02T20:10:00+00:00"), *later]
    assert _applied(events) == list(pd.to_datetime(expected))


def test_a_reset_after_the_sale_was_sent_applies_from_a_later_day():
    sale = {"ts": "2026-12-02T20:00:01+00:00", "kind": "order_submitted", "side": "sell",
            "client_order_id": "tm-20261202-A-sell"}
    events = [_run("2026-12-02T20:00:00+00:00"), sale, _reset("2026-12-02T20:10:00+00:00"),
              _run("2026-12-02T20:30:00+00:00"), _run("2026-12-03T20:30:00+00:00")]
    assert _applied(events) == [pd.Timestamp("2026-12-03")]


@pytest.mark.parametrize("order", [
    [("buy", "2026-12-02T19:59:59+00:00")],   # a buy before the reset
    [("sell", "2026-12-02T20:30:01+00:00")],  # a sell sent after it, by the run that acted on it
], ids=["earlier buy", "later sell"])
def test_other_orders_do_not_delay_a_reset(order):
    sent = [{"ts": ts, "kind": "order_submitted", "side": side} for side, ts in order]
    events = [_reset("2026-12-02T20:00:00+00:00"), _run("2026-12-02T20:30:00+00:00"), *sent]
    assert _applied(events) == [pd.Timestamp("2026-12-02")]


def test_every_reset_is_dated():
    events = [_reset("2026-12-01T15:00:00+00:00"), _run("2026-12-02T20:30:00+00:00"),
              _reset("2026-12-03T15:00:00+00:00"), _run("2026-12-04T20:30:00+00:00")]
    assert compare.reset_days(events) == [(pd.Timestamp("2026-12-01"), pd.Timestamp("2026-12-02")),
                                          (pd.Timestamp("2026-12-03"), pd.Timestamp("2026-12-04"))]


def test_live_equity_dates_a_lagging_run_from_the_download_if_that_ends_later():
    events = [_account("2026-12-07T15:00:00+00:00", "2026-12-03", 1.0)]  # Monday; download ends Friday
    assert compare.live_equity(events, SESSIONS).to_dict() == {pd.Timestamp("2026-12-04"): 1.0}


def test_report_says_which_day_each_reset_was_replayed(tmp_path, monkeypatch, capsys):
    _no_slippage_download(monkeypatch)
    _write(tmp_path, [_account("2026-12-01T15:00:00+00:00", "2026-11-30", 100000.0),
                      _order("fill", "tm-20261201-A-buy", 4.0, 101.0, "filled"),
                      _reset("2026-12-02T15:00:00+00:00"), _run("2026-12-03T20:30:00+00:00"),
                      _reset("2026-12-04T15:00:00+00:00")])
    compare.report_strategy("X", tmp_path, lambda *a: pd.Series(dtype=float), "cmd", SESSIONS)
    out = capsys.readouterr().out
    assert "2 manual reset(s) logged" in out and "['2026-12-03']" in out and "1 not yet" in out


def test_report_does_not_swallow_an_unexpected_backtest_error(tmp_path, monkeypatch):
    _no_slippage_download(monkeypatch)
    _write(tmp_path, [_account("2026-12-01T15:00:00+00:00", "2026-11-30", 100000.0),
                      _order("fill", "tm-20261201-A-buy", 4.0, 101.0, "filled")])

    def shadow(*args):
        raise ValueError("cannot reindex on an axis with duplicate labels")

    with pytest.raises(ValueError, match="duplicate labels"):
        compare.report_strategy("X", tmp_path, shadow, "cmd", SESSIONS)


def test_shadow_momentum_passes_resets_to_the_risk_loop(monkeypatch):
    dates = pd.bdate_range("2025-01-01", "2026-12-04")
    bench = _universe(monkeypatch, dates)
    seen = {}

    def risk_loop(close, *args, resets=()):
        seen["resets"] = resets
        return type("Run", (), {"equity": pd.Series(1.0, index=close.index)})()

    monkeypatch.setattr(compare, "run_with_risk", risk_loop)
    compare.shadow_equity(bench, pd.Timestamp("2026-12-01"), 1.0, ["r"])
    assert seen == {"resets": ["r"]}


@pytest.mark.parametrize("last_bar, expected", [
    ("2026-12-03", {"2026-12-03": 1.0}),                       # both runs saw the same bar: only the first is dated
    ("2026-12-04", {"2026-12-03": 1.0, "2026-12-04": 2.0}),    # the second run's own bar dates it
])
def test_live_equity_does_not_let_a_later_run_overwrite_the_last_downloaded_day(last_bar, expected):
    sessions = SESSIONS[:-1]  # download ends Thursday 12-03
    events = [_account("2026-12-04T15:00:00+00:00", "2026-12-03", 1.0),
              _account("2026-12-07T15:00:00+00:00", last_bar, 2.0)]
    assert compare.live_equity(events, sessions).to_dict() == {pd.Timestamp(d): v for d, v in expected.items()}


def test_report_names_runs_the_download_ends_too_early_to_date(tmp_path, monkeypatch, capsys):
    _no_slippage_download(monkeypatch)
    _write(tmp_path, [_account("2026-12-08T15:00:00+00:00", "2026-12-04", 1.0),  # Tuesday, download ends Friday
                      _order("fill", "tm-20261201-A-buy", 4.0, 101.0, "filled")])
    compare.report_strategy("X", tmp_path, None, "cmd", SESSIONS)
    line = next(l for l in capsys.readouterr().out.splitlines() if l.startswith("Equity ignored"))
    assert "2026-12-08" in line


def test_report_continues_when_the_backtest_fails(tmp_path, monkeypatch, capsys):
    _no_slippage_download(monkeypatch)
    _write(tmp_path, [_account("2026-12-01T15:00:00+00:00", "2026-11-30", 100000.0),
                      _account("2026-12-02T15:00:00+00:00", "2026-12-01", 100500.0),
                      _order("fill", "tm-20261201-A-buy", 4.0, 101.0, "filled")])

    def shadow(*args):
        raise compare.ShadowUnavailable("the stock download is empty")

    eq = compare.report_strategy("X", tmp_path, shadow, "cmd", SESSIONS)
    out = capsys.readouterr().out
    assert "backtest failed: the stock download is empty" in out and "fills vs close" in out
    assert list(eq) == [100000.0, 100500.0]  # head to head needs no backtest


def test_head_to_head_needs_two_common_days():
    a = pd.Series([100.0, 110.0], index=pd.bdate_range("2026-12-01", periods=2))
    assert compare.head_to_head(a, a.iloc[:1], ("a", "b")).empty


def test_live_equity_keeps_a_run_made_after_the_last_downloaded_session():
    events = [_account("2026-12-07T15:00:00+00:00", "2026-12-04", 7.0),   # Monday, download ends Friday
              _account("2026-12-05T15:00:00+00:00", "2026-12-04", 5.0)]   # Saturday after the last session
    assert compare.live_equity(events, SESSIONS).to_dict() == {pd.Timestamp("2026-12-04"): 7.0}


def test_main_refuses_a_short_benchmark_and_passes_it_to_both_shadows(monkeypatch):
    today = pd.Timestamp.now(tz="America/New_York").normalize().tz_localize(None)
    days = pd.bdate_range(end=today - pd.Timedelta(days=1), periods=250)
    frame = pd.DataFrame({"QQQ": range(1, 251)}, index=days, dtype=float)
    monkeypatch.setattr("sys.argv", ["compare.py"])
    monkeypatch.setattr(compare, "load_prices", lambda *a, **k: frame.iloc[-100:])
    with pytest.raises(SystemExit, match="QQQ download"):
        compare.main()
    monkeypatch.setattr(compare, "load_prices", lambda *a, **k: frame)
    seen = []
    monkeypatch.setattr(compare, "shadow_equity", lambda bench, s, i, r: seen.append(("m", len(bench), r)))
    monkeypatch.setattr(compare, "shadow_trend_equity",
                        lambda bench, s, i, resets=(): seen.append(("t", len(bench), resets)))
    monkeypatch.setattr(compare, "report_strategy", lambda name, d, fn, cmd, sessions: fn(days[-1], 1.0, ["r"]))
    compare.main()
    assert seen == [("m", 250, ["r"]), ("t", 250, ["r"])]


def test_main_says_why_head_to_head_is_missing(monkeypatch, capsys):
    today = pd.Timestamp.now(tz="America/New_York").normalize().tz_localize(None)
    days = pd.bdate_range(end=today - pd.Timedelta(days=1), periods=250)
    monkeypatch.setattr("sys.argv", ["compare.py"])
    monkeypatch.setattr(compare, "load_prices", lambda *a, **k: pd.DataFrame({"QQQ": 1.0}, index=days))
    monkeypatch.setattr(compare, "report_strategy", lambda *a: pd.Series([1.0], index=days[-1:]))
    compare.main()
    assert "Head to head not shown" in capsys.readouterr().out


@pytest.mark.parametrize("ts, can_act", [
    ("2026-12-02T19:59:00+00:00", False),  # 14:59 New York: 61 min to the close, too early
    ("2026-12-02T20:00:00+00:00", True),   # 15:00: 60 min, the first minute orders are accepted
    ("2026-12-02T20:44:00+00:00", True),   # 15:44
    ("2026-12-02T20:45:00+00:00", False),  # 15:45: 15 min left, the broker's own bound is checked per order
    ("2026-06-02T19:30:00+00:00", True),   # 15:30 EDT, before 2026-12-02 so the old window applies: it follows New York time, not fixed UTC
    ("2026-06-02T20:30:00+00:00", False),  # 16:30 EDT
])
def test_orders_can_be_sent_only_inside_the_window(ts, can_act):
    assert compare.can_send_orders(_run(ts)) is can_act


@pytest.mark.parametrize("ts, can_act", [
    ("2026-12-01T15:30:00+00:00", True),   # 10:30 EST on the last day of closing orders: the old window still applies
    ("2026-12-01T14:29:00+00:00", False),  # 09:29 EST: before the old window
    ("2026-12-01T14:30:00+00:00", True),   # 09:30 EST: the old window starts here
    ("2026-12-01T20:44:00+00:00", True),   # 15:44 EST
    ("2026-12-01T20:45:00+00:00", False),  # 15:45 EST: the old window ends here
    ("2026-12-02T15:30:00+00:00", False),  # 10:30 EST on the first day of day orders: the new window applies
])
def test_runs_before_day_orders_keep_the_old_window(ts, can_act):
    assert compare.can_send_orders(_run(ts)) is can_act


@pytest.mark.parametrize("ts, can_act", [
    ("2027-06-02T18:59:00+00:00", False),  # 14:59 EDT, after the change to day orders: summer follows New York time too
    ("2027-06-02T19:00:00+00:00", True),   # 15:00 EDT
    ("2027-06-02T19:44:00+00:00", True),   # 15:44 EDT
    ("2027-06-02T19:45:00+00:00", False),  # 15:45 EDT
])
def test_the_day_order_window_follows_new_york_time_in_summer(ts, can_act):
    assert compare.can_send_orders(_run(ts)) is can_act
