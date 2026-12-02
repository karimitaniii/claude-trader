"""Roadmap step 6: compare live paper results with what the backtest expected.

Reads the JSONL logs of the momentum runner (live.py, logs/) and the QQQ-trend runner
(trend_live.py, logs/trend/) and re-runs the same strategy ("shadow" backtest) from each one's first live
trade day, starting at the same equity, then reports:
  - live vs shadow equity and the tracking gap,
  - fill slippage vs the day's unadjusted close (the backtest assumes 5 bps slippage + 5 bps fees),
  - failed orders and alerts,
  - with both strategies live: their live equity head to head since the later start.

    python compare.py                       # both strategies
    python compare.py --strategy trend      # momentum | trend | both

The trend shadow mirrors the live runner, not the research backtest: 98% target weight, orders only when the
on/off state changes (the position drifts in between), the same kill switch, and no interest on cash.
Both shadows replay logged manual kill-switch resets. Every run downloads fresh prices.
"""
from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pandas as pd

from backtest import FEES, SLIPPAGE
from data import BENCHMARK, load_prices, load_raw_closes
from live import ET, LIMITS, LOG_DIR, MAX_DATA_AGE_DAYS, PARAMS, previous_month_end
from risk import KillSwitch, replay_reset, run_with_risk, trend_ok
from signals import target_weights, targets_from_signal_day
from trend_live import LIMITS as TREND_LIMITS, LOG_DIR as TREND_LOG_DIR, TARGET_WEIGHT
from universe import load_universe, symbol_groups, unpriced_members

# New York (hour, minute) in which `can_submit_order` accepts orders on a full day: from 60 until 15 minutes before 16:00
ORDER_WINDOW = ((15, 0), (15, 45))
# Runs before this New York date sent closing orders, which `can_submit_order` accepted all day from the open
CLOSING_ORDERS_UNTIL = pd.Timestamp("2026-12-02")
CLOSING_ORDER_WINDOW = ((9, 30), (15, 45))
Resets = Sequence[tuple[pd.Timestamp, pd.Timestamp]]  # (day logged, day applied) per manual kill-switch reset


class ShadowUnavailable(ValueError):
    """The downloaded prices cannot produce the momentum backtest."""


def read_events(log_dir: Path) -> list[dict]:
    return [json.loads(line) for f in sorted(log_dir.glob("*.jsonl")) for line in f.read_text().splitlines() if line]


def event_day(event: dict) -> pd.Timestamp:
    """New York date on which the event was logged."""
    return pd.Timestamp(event["ts"]).tz_convert(ET).normalize().tz_localize(None)


def can_send_orders(run: dict) -> bool:
    """True for a `--submit` run started on a weekday while orders could be sent (the window in force on that day)."""
    # shortcut: holidays and early (13:00) closes are not known here (a send at 12:00-12:45 on an early-close day is
    # missed), and a run that then aborted still counts, so a reset can be dated too early or too late; check the reset days the report prints, add a calendar if one is ever wrong.
    t = pd.Timestamp(run["ts"]).tz_convert(ET)
    start, end = CLOSING_ORDER_WINDOW if t.tz_localize(None).normalize() < CLOSING_ORDERS_UNTIL else ORDER_WINDOW
    return run["mode"] == "submit" and t.weekday() < 5 and start <= (t.hour, t.minute) < end


def reset_days(events: list[dict]) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """(Day logged, day it reaches the account) per manual reset. It reaches the account with the first later run that
    can send orders, skipping a day whose sale was already sent when the reset was made (it still fills at that close).
    A reset no run has acted on yet is left out."""
    days = []
    for reset in (e for e in events if e["kind"] == "manual_reset"):
        at = pd.Timestamp(reset["ts"])
        sold = {event_day(e) for e in events
                if e["kind"] == "order_submitted" and e["side"] == "sell" and pd.Timestamp(e["ts"]) <= at}
        later = [event_day(e) for e in events if e["kind"] == "run_start" and pd.Timestamp(e["ts"]) > at
                 and can_send_orders(e) and event_day(e) not in sold]
        if later:
            days.append((event_day(reset), min(later)))
    return days


def undated(event: dict, sessions: pd.DatetimeIndex) -> bool:
    """True if the benchmark download cannot say which close a weekday `account` event reports: it has no row for the
    run's day (holiday or gap), or it and the run's own prices end more than one weekday before it."""
    ran = event_day(event)
    if ran <= sessions[-1]:
        return ran not in sessions
    return len(pd.bdate_range(max(sessions[-1], pd.Timestamp(event["last_bar"])), ran)) > 2


def live_equity(events: list[dict], sessions: pd.DatetimeIndex) -> pd.Series:
    """Account equity at each close, from `account` events. `last_close_equity` is the broker's figure for the session
    before the run, so it is filed there even if that run's price download (`last_bar`) lagged a day.
    Weekend runs, holidays inside `sessions` and `undated` runs are skipped. A holiday right after the last session
    cannot be told apart until the download reaches a later day."""
    rows = {}
    for e in events:
        if e["kind"] != "account":
            continue
        ran = event_day(e)
        if ran.weekday() >= 5 or undated(e, sessions):
            continue
        day = max([pd.Timestamp(e["last_bar"]), *sessions[sessions < ran][-1:]])
        rows[day] = e["last_close_equity"]
    # the explicit index keeps an empty result comparable with dates
    return pd.Series(list(rows.values()), index=pd.DatetimeIndex(list(rows)), dtype=float).sort_index()


def executions(events: list[dict]) -> list[dict]:
    """Orders that traded any shares: fills, and partly filled orders that ended canceled, expired or similar.
    One per order: live.py logs an order again if a log write failed."""
    return list({e["client_order_id"]: e for e in events
                 if e["kind"] in ("fill", "order_final") and e.get("filled_qty") and e.get("filled_avg_price")}.values())


def trade_date(client_order_id: str) -> pd.Timestamp:
    """Order ids look like tm-YYYYMMDD-SYMBOL-side."""
    return pd.Timestamp(client_order_id.split("-")[1])


def fill_slippage(events: list[dict], close: pd.DataFrame) -> pd.DataFrame:
    """Per executed order: signed cost vs that day's close in bps (positive = worse than the close)."""
    rows = []
    for e in executions(events):
        day, sym = trade_date(e["client_order_id"]), e["symbol"]
        ref = close[sym].get(day, np.nan) if sym in close else np.nan
        sign = 1 if e["side"] == "buy" else -1
        rows.append({"date": day, "symbol": sym, "side": e["side"], "qty": e["filled_qty"],
                     "fill": e["filled_avg_price"], "close": ref,
                     "slippage_bps": sign * (e["filled_avg_price"] / ref - 1) * 1e4})
    return pd.DataFrame(rows, columns=["date", "symbol", "side", "qty", "fill", "close", "slippage_bps"])


def shadow_equity(
    bench: pd.Series, start: pd.Timestamp, init_equity: float, resets: Resets = ()
) -> pd.Series:
    """Backtest the live configuration from `start`, beginning with `init_equity` in cash. Empty if prices do not
    reach `start` yet."""
    stocks, eligible = load_universe("pit", refresh=True)
    if stocks.empty:
        raise ShadowUnavailable("the stock download is empty: run again later")
    if start not in stocks.index:
        return pd.Series(dtype=float)
    signal_day = previous_month_end(stocks.index, start)
    if signal_day is None:
        raise ShadowUnavailable(f"no price data before the month of {start.date()}: cannot rebuild the first signal")
    first = targets_from_signal_day(stocks, signal_day, eligible=eligible, **PARAMS)
    if first is None:
        raise ShadowUnavailable(f"no momentum signal on {signal_day.date()}: the stock download is short; run again later")
    # shortcut: warns on the first signal day and the last day only (live.py aborts on more kinds of gap).
    unpriced = unpriced_members([signal_day, stocks.index[-1]])
    if unpriced:
        print(f"WARNING: no price for {unpriced} on {signal_day.date()} or {stocks.index[-1].date()}: the backtest "
              "picks or equity may be wrong. Run again.")
    weights = target_weights(stocks, eligible=eligible, **PARAMS)
    weights.loc[:start] = np.nan  # nothing before live trading began
    # shortcut: the first live trade may be mid-month on the previous month-end signal; mirror that. After a reset in
    # a month with no recorded rebalance, live trades at once but this waits a month: mirror that if it ever happens.
    weights.loc[start] = first
    run = run_with_risk(stocks, weights, symbol_groups(stocks.columns), bench, LIMITS, FEES + SLIPPAGE, init_equity,
                        resets=resets)
    return run.equity.loc[start:]


def shadow_trend_equity(
    bench: pd.Series, start: pd.Timestamp, init_equity: float, window: int = TREND_LIMITS.trend_window,
    target_weight: float = TARGET_WEIGHT, cost_rate: float = FEES + SLIPPAGE,
    resets: Resets = (),
) -> pd.Series:
    """Equity of the live trend rule from `start` (the first live trade day), beginning in cash.

    Timing as live: the signal from day t-1's close is an order filled at day t's close. The position is
    only traded when the on/off state changes, so its weight drifts with QQQ in between (as in the live
    runner). The live kill switch sells at the close after the breaching one and stays out until a reset in
    `resets`. Costs are charged on traded notional; cash earns nothing.
    """
    if start not in bench.index:
        return pd.Series(dtype=float)
    on = trend_ok(bench, window).shift(1)        # state ordered at close t-1, filled at close t
    ret = bench.pct_change()
    days = bench.loc[start:].index
    reset_rows = {days.searchsorted(applies): days.searchsorted(logged) for logged, applies in sorted(resets)}
    kill = KillSwitch(TREND_LIMITS)
    kill.update(init_equity, False)
    value, weight, state = init_equity, 0.0, False
    out = {}
    for i, day in enumerate(days):
        if i in reset_rows:
            replay_reset(kill, list(out.values()), reset_rows[i], init_equity)
        if i > 0:                                 # the first live fill happens at `start`'s close
            value *= 1 + weight * ret[day]
            weight = weight * (1 + ret[day]) / (1 + weight * ret[day])   # QQQ share of equity after the move
        want = False if kill.killed else bool(on[day]) if pd.notna(on[day]) else True
        if want != state:
            new_weight = target_weight if want else 0.0
            value *= 1 - abs(new_weight - weight) * cost_rate
            weight, state = new_weight, want
        out[day] = value
        kill.update(value, False)                 # the trend flag only matters for automatic re-arm, which is off
    return pd.Series(out, dtype=float)


def head_to_head(a: pd.Series, b: pd.Series, names: tuple[str, str]) -> pd.DataFrame:
    """Both equity curves rebased to 1.0 on their first common date, with total return and max drawdown."""
    both = pd.DataFrame({names[0]: a, names[1]: b}).dropna()
    if len(both) < 2:  # one day has no return yet
        return pd.DataFrame()
    rebased = both / both.iloc[0]
    summary = pd.DataFrame({
        "return": rebased.iloc[-1] - 1,
        "max drawdown": (rebased / rebased.cummax() - 1).min(),
    })
    summary.attrs["start"], summary.attrs["end"] = rebased.index[0], rebased.index[-1]
    return summary


def report_strategy(
    name: str, log_dir: Path, shadow_fn, submit_cmd: str, sessions: pd.DatetimeIndex
) -> pd.Series | None:
    """Print the live-vs-shadow report for one strategy. Returns its live equity from the close before the first
    trade, or None if nothing traded."""
    events = read_events(log_dir)
    traded = executions(events)
    fills = [e for e in events if e["kind"] == "fill"]
    alerts = [e for e in events if e["kind"] == "alert"]
    failed = [e for e in events if e["kind"] == "order_final"]
    print(f"\n##### {name} #####")
    print(f"Log events: {len(events)} | fills: {len(fills)} | failed/cancelled orders: {len(failed)} "
          f"(partly filled: {sum(e['kind'] == 'order_final' for e in traded)}) | alerts: {len(alerts)}")
    for a in alerts[-5:]:
        print(f"  alert {a['ts']}: {a['message']}")
    pending = sorted({e["client_order_id"] for e in events if e["kind"] == "order_submitted"}
                     - {e["client_order_id"] for e in fills + failed})
    if pending:
        print(f"{len(pending)} submitted order(s) with no logged outcome, left out below: {pending}. A daily runner run "
              "(a dry run is enough) logs outcomes from the last 7 days.")
    if not traded:
        print(f"No logged fills in {log_dir}: nothing to compare. Orders are sent by `{submit_cmd}`; a later run logs "
              "their fills.")
        return None

    start = min(trade_date(e["client_order_id"]) for e in traded)
    equity = live_equity(events, sessions)
    ignored = sorted({str(event_day(e).date()) for e in events
                      if e["kind"] == "account" and event_day(e).weekday() < 5 and undated(e, sessions)})
    if ignored:
        print(f"Equity ignored for runs on {ignored}: the {BENCHMARK} download has no row for those days, or ends too "
              "early to date them. Expected on exchange holidays; otherwise run again.")
    before = equity[equity.index < start]
    compared = None
    print(f"\n=== {name}: live paper vs backtest from {start.date()} ===")
    if before.empty:
        print(f"Equity not compared: no equity logged before {start.date()}, so there is no starting value.")
    else:
        init = before.iloc[-1]
        resets = reset_days(events)
        logged = sum(e["kind"] == "manual_reset" for e in events)
        if logged:
            applied = [str(day.date()) for _, day in resets]
            print(f"{logged} manual reset(s) logged; replayed in the backtest from {applied}, "
                  f"{logged - len(resets)} not yet (no later --submit run in time).")
        try:
            shadow = shadow_fn(start, init, resets)
        except ShadowUnavailable as e:  # the fills below and the other strategy do not depend on it
            print(f"Equity not compared: the backtest failed: {e}")
        else:
            both = pd.DataFrame({"live": equity, "backtest": shadow}).dropna()
            if both.empty:
                print("Backtest: no day to compare yet (prices or logged equity do not reach the first trade day). "
                      "Run again after the next daily run.")
            else:
                both["gap %"] = (both["live"] / both["backtest"] - 1) * 100
                print(both.tail(15).round(2).to_string())
                last = both.iloc[-1]
                print(f"Return from {init:,.0f} through {both.index[-1].date()}: live {last.live / init - 1:+.2%}, "
                      f"backtest {last.backtest / init - 1:+.2%}, gap {last['gap %']:+.2f} pts")
        compared = equity.loc[before.index[-1]:]

    slip = fill_slippage(events, load_raw_closes(sorted({e["symbol"] for e in traded}), start))
    print(f"\n=== {name}: fills vs close (backtest assumes {SLIPPAGE * 1e4:.0f} bps slippage + {FEES * 1e4:.0f} bps fees) ===")
    print(slip.round({"fill": 2, "close": 2, "slippage_bps": 2}).to_string(index=False))
    missing = int(slip["slippage_bps"].isna().sum())
    if missing:
        print(f"{missing} fill(s) have no close (today's, or the download failed): left out of the figures below.")
    if missing < len(slip):
        print(f"Mean slippage {slip['slippage_bps'].mean():.1f} bps, worst {slip['slippage_bps'].max():.1f} bps")
    return compared


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--strategy", choices=["momentum", "trend", "both"], default="both")
    args = ap.parse_args()

    bench = load_prices([BENCHMARK], refresh=True)[BENCHMARK].dropna()
    today = pd.Timestamp.now(tz=ET).normalize().tz_localize(None)
    if len(bench) < TREND_LIMITS.trend_window or (today - bench.index[-1]).days > MAX_DATA_AGE_DAYS:
        raise SystemExit(f"{BENCHMARK} download is empty, short or stale: nothing compared. Run again later.")

    live_eq: dict[str, pd.Series] = {}
    if args.strategy in ("momentum", "both"):
        def momentum_shadow(start: pd.Timestamp, init: float, resets: Resets) -> pd.Series:
            return shadow_equity(bench, start, init, resets)

        eq = report_strategy("Momentum", LOG_DIR, momentum_shadow, "python live.py --submit", bench.index)
        if eq is not None:
            live_eq["momentum"] = eq
    if args.strategy in ("trend", "both"):
        def trend_shadow(start: pd.Timestamp, init: float, resets: Resets) -> pd.Series:
            return shadow_trend_equity(bench, start, init, resets=resets)

        eq = report_strategy("QQQ trend", TREND_LOG_DIR, trend_shadow, "python trend_live.py --submit", bench.index)
        if eq is not None:
            live_eq["trend"] = eq
    h2h = pd.DataFrame()
    if len(live_eq) == 2:
        h2h = head_to_head(live_eq["momentum"], live_eq["trend"], ("momentum", "trend"))
        if len(h2h):
            print(f"\n=== Live head to head, {h2h.attrs['start'].date()} .. {h2h.attrs['end'].date()} "
                  f"(each account's own equity, rebased) ===")
            print(h2h.round(4).to_string())
            print("Weeks, not days, before this means anything: one month of paper results is noise.")
    if args.strategy == "both" and (len(live_eq) < 2 or h2h.empty):
        print("\nHead to head not shown: it needs two days both accounts have equity for, from their first trades.")


if __name__ == "__main__":
    main()
