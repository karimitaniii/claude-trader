"""Daily paper-trading runner (Alpaca PAPER account only).

Run once per trading day between 15:00 and 15:35 ET (orders are refused earlier than 60 and later than 15
minutes before the close):

    python live.py              # dry run against the paper account: plan + log, submit nothing
    python live.py --submit     # submit day market orders to the paper account
    python live.py --offline    # dry run with no broker at all ($100k simulated account)
    python live.py --reset-kill-switch   # only after a kill, once reviewed: re-arm at previous-close equity

Each run:
  0. exits unless the broker's account number equals ALPACA_ACCOUNT_NUMBER (also for --reset-kill-switch), and
     then if the state file is damaged (a missing one only alerts),
  1. aborts if the account holds QQQ (probably the trend account),
  2. updates the drawdown kill switch with last close equity (once per day); if killed, alerts and
     liquidates (with --submit) before touching any other data, and stays in cash until a manual reset,
  3. logs fills/final status of earlier orders,
  4. refreshes prices and drops today's (incomplete) bar, so decisions use the last close only;
     aborts on stale prices or a short or out-of-date QQQ history,
  5. if no rebalance is recorded for this month: targets from the previous month-end close (same as
     the backtest), passed through the risk layer, turned into whole-share day market orders; aborts if
     stock and QQQ trading days differ from the momentum lookback day on or either repeats a date, or if a member
     lacks a price on a momentum day when it was already a member; alerts (without aborting) if it joined later.

With --submit, only one rebalance batch is attempted per day, accepted or not, a failed sell stops the buys, and no
order goes out once the New York date has changed since the run started. A rebalance sends its buys only after every
sell has filled, waiting about 2 minutes; otherwise it sends none and the month is not recorded. Kill-switch
liquidations are not limited this way, and may go out earlier than 60 minutes before the close, but not later than 15.
A run exits while another run of the same strategy is going, and if the lock file cannot be used it only liquidates a
killed account.

Everything goes to logs/YYYY-MM-DD.jsonl; alerts are also printed to stderr.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from broker import AlpacaPaperBroker, Broker, OrderRequest, PaperSimBroker
from data import BENCHMARK, load_prices
from risk import KillSwitch, RiskLimits, apply_limits, trend_ok
from signals import targets_from_signal_day
from universe import load_universe, symbol_groups, unpriced_members, unpriced_symbols

ROOT = Path(__file__).parent
STATE_FILE = ROOT / "state" / "live_state.json"
LOG_DIR = ROOT / "logs"
ET = ZoneInfo("America/New_York")

PARAMS = {"top_n": 8, "lookback": 252, "skip": 21}  # untuned defaults, same as backtest.py
LIMITS = RiskLimits()
ORDER_PREFIX = "tm"
ACCOUNT_ENV, TREND_ACCOUNT_ENV = "ALPACA_ACCOUNT_NUMBER", "ALPACA_TREND_ACCOUNT_NUMBER"
MAX_DATA_AGE_DAYS = 5
SELL_FILL_WAIT_SECONDS = 120  # a judgement: how long Alpaca paper takes to fill a day sell has not been measured
SELL_POLL_SECONDS = 5  # each pending sell costs a request per poll, and Alpaca allows 200 requests a minute
FINAL_STATUSES = frozenset({"filled", "canceled", "expired", "rejected", "done_for_day", "replaced"})


# ---------- pure helpers (unit tested) ----------

def completed_bars(df: pd.DataFrame | pd.Series, today: pd.Timestamp):
    """Drop rows dated today or later: during market hours yfinance returns a partial bar."""
    return df.loc[df.index.normalize() < today.normalize()]


def previous_month_end(index: pd.DatetimeIndex, today: pd.Timestamp) -> pd.Timestamp | None:
    """Last trading day in `index` before the current calendar month (the backtest's signal day)."""
    before = index[index < pd.Timestamp(year=today.year, month=today.month, day=1)]
    return before[-1] if len(before) else None


def plan_orders(
    target_w: pd.Series, positions: dict[str, float], prices: pd.Series, equity: float, date_tag: str
) -> list[OrderRequest]:
    """Whole-share orders that move current positions to target weights. Sells first."""
    symbols = sorted(set(target_w[target_w > 0].index) | set(positions))
    orders = []
    for s in symbols:
        w = float(target_w.get(s, 0.0))
        px = float(prices.get(s, float("nan")))
        if w > 0 and not (px > 0):
            raise ValueError(f"no usable price for target {s}")
        target_qty = math.floor(w * equity / px) if w > 0 else 0
        delta = target_qty - positions.get(s, 0.0)
        if abs(delta) < 1e-9:
            continue
        side = "buy" if delta > 0 else "sell"
        qty = int(abs(delta)) if side == "buy" else int(math.ceil(abs(delta) - 1e-9))
        if qty > 0:
            orders.append(OrderRequest(s, qty, side, f"{ORDER_PREFIX}-{date_tag}-{s}-{side}"))
    return sorted(orders, key=lambda o: o.side != "sell")


def liquidation_orders(positions: dict[str, float], date_tag: str) -> list[OrderRequest]:
    return [
        OrderRequest(s, int(math.ceil(q)), "sell", f"{ORDER_PREFIX}-{date_tag}-{s}-kill")
        for s, q in sorted(positions.items()) if q > 0
    ]


# ---------- state and logging ----------

def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"last_rebalance_month": None, "last_submit_day": None, "last_kill_check": None, "kill": None,
            "logged_orders": []}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, default=str))
    os.replace(tmp, STATE_FILE)  # atomic: an interrupted save leaves the previous state, never half a file


def log_event(kind: str, required: bool = False, **data) -> bool:
    """Append to the day's log and print; True if written. A failed write is only reported, unless `required`."""
    now = datetime.now(timezone.utc)
    rec = {"ts": now.isoformat(timespec="seconds"), "kind": kind, **data}
    written = True
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_DIR / f"{now.astimezone(ET).date()}.jsonl", "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
    except OSError as e:
        if required:
            raise
        written = False
        print(f"[alert] could not write the log: {e!r}", file=sys.stderr)
    line = f"[{kind}] " + ", ".join(f"{k}={v}" for k, v in data.items() if k not in ("targets", "orders"))
    print(line, file=sys.stderr if kind in ("alert", "error") else sys.stdout)
    return written


def kill_switch_from_state(state: dict) -> KillSwitch:
    ks = KillSwitch(LIMITS)
    if state.get("kill"):
        ks.peak, ks.killed, ks.days_killed = state["kill"]["peak"], state["kill"]["killed"], state["kill"]["days_killed"]
    return ks


def kill_switch_to_state(ks: KillSwitch) -> dict:
    return {"peak": ks.peak, "killed": ks.killed, "days_killed": ks.days_killed}


def read_state(path: Path, load: Callable[[], dict]) -> dict:
    """`load()`, checked. A missing file, or one with no saved kill switch and no check date, only warns (normal on a
    first run). A damaged one exits and is left alone: going on without it would forget the kill switch's peak and any
    kill."""
    try:
        found = path.exists()
        if not found:
            log_event("alert", message=f"no state file {path.name}: starting fresh. Normal only on a first run; if this "
                      "account has traded, its kill-switch peak and any kill are forgotten (see RUNBOOK.md)")
        state = load()
        kill, logged = state["kill"], state["logged_orders"]
        # the order dates are compared as text: a number never matches, so a second batch would go out
        dates = (state.get("last_submit_day"), state.get("last_rebalance_month"))
        # np.isnan: KillSwitch.update calls it, and it raises on integers past 64 bits. A fired switch returns before
        # that call, so such a file must still load there and liquidate.
        if not (isinstance(logged, list) and all(isinstance(d, (str, type(None))) for d in dates) and (kill is None or (
                math.isfinite(kill["peak"]) and isinstance(kill["killed"], bool)
                and (kill["killed"] or not np.isnan(kill["peak"])) and isinstance(kill["days_killed"], int)
                and bool not in (type(kill["peak"]), type(kill["days_killed"]))))):  # bool passes as a number
            raise ValueError("a value of the wrong type")
        if kill is None and state.get("last_kill_check") is not None:  # saved together: the kill switch was removed
            raise ValueError("a kill check date but no kill switch")
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as e:
        log_event("alert", message=f"damaged state file {path.name} ({type(e).__name__}: {e}). Nothing done: no "
                  "kill-switch check, reset or orders, so a killed account is NOT being liquidated. Check the "
                  "dashboard now (see RUNBOOK.md)")
        raise SystemExit(1)
    if found and state["kill"] is None:
        log_event("alert", message=f"no saved kill switch in {path.name}: its peak starts again from the last close and "
                  "any kill is forgotten. Normal only if this account has not traded (see RUNBOOK.md)")
    return state


def refuse_unless_killed(ks: KillSwitch) -> None:
    """A reset restarts the peak at the last close, so on a switch that has not fired it only delays the stop."""
    if not ks.killed:
        log_event("alert", message="nothing reset: the kill switch has not fired (see RUNBOOK.md)")
        raise SystemExit(1)


# ---------- the run ----------

@contextmanager
def only_run(state_file: Path) -> Iterator[bool]:
    """One run (or reset) per state file at a time. Each saves the whole state when it ends, so an overlapping one
    would overwrite the other's records. The system drops the lock when the process ends, however it ends.
    Yields False if the lock file cannot be used: the caller may then only liquidate a killed account."""
    lock, locked = None, False
    try:
        try:
            state_file.parent.mkdir(parents=True, exist_ok=True)
            lock = open(state_file.with_suffix(".lock"), "a")  # "a": an existing file opens even on a full disk
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except BlockingIOError:
            log_event("alert", message="another run of this strategy is still going: nothing done, so a killed account "
                      "is not being liquidated by THIS run. Let the other one end (or stop it), then run again")
            raise SystemExit(1)
        except OSError as e:  # a liquidation must still be able to go out
            log_event("alert", message=f"could not lock the state file: {e!r}; only a kill-switch liquidation can run "
                      "like this, so make sure no other run is going")
        yield locked
    finally:
        if lock:
            lock.close()


def may_save(state: dict, locked: bool) -> bool:
    """Without the lock only a killed account's state is written: it never rebalances, and the kill must be kept."""
    return locked or bool((state.get("kill") or {}).get("killed"))


def refuse_without_lock() -> None:
    log_event("alert", message="nothing sent or saved: without the lock only a kill-switch liquidation runs. Fix the "
              "lock file (see RUNBOOK.md), then run again")
    raise SystemExit(1)


def record_attempt(state: dict, today: pd.Timestamp, save: Callable[[dict], None]) -> Callable[[], None]:
    """Put on disk that an order is about to go out today, so no later run (even after a killed process) sends
    another batch the same day. Kill-switch liquidations do not record or check this.
    Returns an undo for when the run is refused after all, before any order was sent. If the undo cannot save, the
    day stays used (the safe side) and the error surfaces."""
    day, before = today.date().isoformat(), state.get("last_submit_day")
    save({**state, "last_submit_day": day})
    state["last_submit_day"] = day  # only once saved: a failed save sends nothing, so must not use up the day

    def undo() -> None:
        save({**state, "last_submit_day": before})
        state["last_submit_day"] = before

    return undo


def log_order_updates(broker: Broker, state: dict, today: pd.Timestamp) -> None:
    since = (today - timedelta(days=7)).date().isoformat()
    for o in broker.orders_since(since):
        cid = o.get("client_order_id") or ""
        if cid.startswith(ORDER_PREFIX + "-") and o["status"] in FINAL_STATUSES and cid not in state["logged_orders"]:
            written = log_event("fill" if o["status"] == "filled" else "order_final", **o)
            if o["status"] != "filled":
                written &= log_event("alert", message=f"order {cid} ended {o['status']}", filled_qty=o["filled_qty"])
            if written:  # otherwise a later run logs it again (compare.py reads fills from the log)
                state["logged_orders"].append(cid)
    state["logged_orders"] = state["logged_orders"][-1000:]


def require_account(broker: Broker, env: str, other_env: str) -> None:
    """Exit unless the broker's account number is the one in `env`. Call before reading state or sending orders.
    Account numbers are never printed or logged."""
    expected, other = (os.environ.get(name, "").strip().upper() for name in (env, other_env))
    try:
        actual = broker.account_number()
        if actual is None:  # PaperSimBroker (offline)
            return
        if not expected:
            why = f"{env} is not set"
        elif expected == other:
            why = f"{env} and {other_env} hold the same number"
        elif actual.strip().upper() != expected:
            why = f"the broker's account is not the one in {env}; check the loaded keys and that variable"
        else:
            return
    except Exception as e:
        why = f"cannot verify the account ({type(e).__name__})"  # the message could contain the number
    log_event("alert", message=f"wrong-account guard: {why}. Nothing done: no kill-switch check, reset or orders, "
              "so a killed account is NOT being liquidated. Fix before the cutoff (see RUNBOOK.md)")
    raise SystemExit(1)


def missing_last_session(broker: Broker, today: pd.Timestamp, last_bar: pd.Timestamp) -> bool:
    """Alert if the newest price bar is older than the previous trading session (the signal would be out of date)."""
    expected = broker.previous_session(today.date())
    if expected is None or last_bar.date() >= expected:
        return False
    log_event("alert", message=f"last bar {last_bar.date()} but the previous session was {expected}; aborting")
    return True


def mismatched_days(stocks: pd.DatetimeIndex, bench: pd.DatetimeIndex, signal_day: pd.Timestamp) -> dict[str, list]:
    """Dates either index repeats; else dates only one of them has, from the momentum lookback day on; empty if none.
    The score counts rows, so a repeated day, or one missing for every stock, moves the comparison days (or the signal
    day) without leaving a blank price."""
    found = {f"repeated in {name}": index[index.duplicated()].unique()
             for name, index in (("stocks", stocks), (BENCHMARK, bench))}
    if not any(map(len, found.values())):  # get_loc needs unique dates
        # the earlier of the two lookback days: a download short of rows must not shrink the window it is checked over
        start = min(i[max(i.get_loc(signal_day) - PARAMS["lookback"], 0)] for i in (stocks, bench))
        ours, theirs = stocks[stocks >= start], bench[bench >= start]
        found = {"only in stocks": ours.difference(theirs), f"only in {BENCHMARK}": theirs.difference(ours)}
    return {what: [str(d.date()) for d in days] for what, days in found.items() if len(days)}


def history_is_incomplete(index: pd.DatetimeIndex, eligible: pd.DataFrame, signal_day: pd.Timestamp) -> bool:
    """Alert on members with no real price on either day momentum compares: a truncated download would otherwise
    change the picks. True (abort) if one was already a member on that day, so it was listed and the data is missing.
    Otherwise a warning only, because a newly listed name lacks that history for good reason.
    Days missing from `index` itself are `mismatched_days`' job."""
    at = index.get_loc(signal_day)
    days = [index[at - n] for n in (PARAMS["lookback"], PARAMS["skip"]) if at >= n]
    members = list(eligible.columns[eligible.loc[signal_day].astype(bool)])
    missing = {day: names for day in days if (names := unpriced_symbols(members, day))}
    gaps = {str(day.date()): held for day, names in missing.items()
            if (held := [s for s in names if eligible.at[day, s]])}
    if gaps:
        log_event("alert", message=f"incomplete momentum history (date: members then without a price) {gaps}; "
                  "aborting, re-run to download again")
        return True
    if missing:
        listed = {str(day.date()): names for day, names in missing.items()}
        log_event("alert", message=f"incomplete momentum history (date: names without a price) {listed}. Not "
                  "aborting; see RUNBOOK.md")
    return False


def unfilled_sells(broker: Broker, sells: list[dict]) -> list[str]:
    """Wait about SELL_FILL_WAIT_SECONDS for the accepted `sells` (submit replies) to fill. Returns what was not seen
    to fill, empty when all did. Gives up at once on a sell that has ended unfilled; a failed lookup is retried until
    the limit. No lookup starts after a dead sell, or more than one poll past the limit, so slow answers can leave a
    sell never reached: it is returned as "not looked up" even if it has filled. Nothing is cancelled."""
    waiting = {s["id"]: (s["symbol"], "not looked up") for s in sells}
    deadline = time.monotonic() + SELL_FILL_WAIT_SECONDS
    logged: set[str] = set()
    while True:
        ended = False
        for order_id, (symbol, _) in list(waiting.items()):
            # per lookup, as a slow one takes up to a request timeout; one poll of grace, as the look after the last
            # pause lands just past the limit
            if ended or time.monotonic() >= deadline + SELL_POLL_SECONDS:
                break
            try:
                o = broker.order(order_id)
            except Exception as e:  # unknown is not filled
                if order_id not in logged:  # once per order: a retry that works would otherwise leave no trace
                    logged.add(order_id)
                    log_event("error", where="order_lookup", symbol=symbol, error=repr(e))
                waiting[order_id] = (symbol, f"lookup failed: {e!r}")
                continue
            if o["status"] == "filled":
                del waiting[order_id]
            else:
                waiting[order_id] = (symbol, f"{o['status']} ({o.get('filled_qty', 0):g} filled)")
                ended = o["status"] in FINAL_STATUSES
        if not waiting or ended or time.monotonic() >= deadline:
            return [f"{symbol} {state}" for symbol, state in waiting.values()]
        time.sleep(SELL_POLL_SECONDS)


def submit_all(
    broker: Broker, orders: list[OrderRequest], submit: bool,
    before_first_send: Callable[[], Callable[[], None]] | None = None,
    date_changed: Callable[[], bool] | None = None, liquidation: bool = False, wait_for_sells: bool = False,
) -> bool:
    """Plan lines, then with `submit` the orders in the given order (sells first). True if there was nothing to
    send or every order was accepted. A failed sell stops the buys. With `wait_for_sells`, accepted sells must also
    fill (see `unfilled_sells`) before any buy goes out, and True then means they did. `before_first_send` runs once,
    just before the first order goes out, and returns an undo that runs if the check right after it refuses (nothing
    was sent then). `date_changed` is asked before each order, and True stops the batch: a rebalance must not go out
    on another day than the one it is planned and recorded under. Liquidations pass none of these."""
    if not orders:
        log_event("no_orders")
        return True
    for o in orders:  # printed in full before anything is sent: --submit re-plans, so it can differ from the dry run
        log_event("planned_order", **asdict(o))
    if not submit:
        log_event("dry_run", n_orders=len(orders), orders=[asdict(o) for o in orders])
        return False
    all_ok, sell_failed = True, False

    def refusal() -> str | None:  # why nothing more may go out right now; None when the next order may
        try:
            ok, why = broker.can_submit_order(allow_early=True) if liquidation else broker.can_submit_order()  # per order: a slow batch can cross the cutoff
        except Exception as e:  # cannot tell the time to close: send nothing more
            log_event("error", where="cutoff_check", error=repr(e))
            return f"cutoff check failed: {e!r}"
        if ok and date_changed and date_changed():  # asked last: a machine that slept wakes into an open market
            return "the New York date changed since the run started"
        return None if ok else why

    sold: list[dict] = []  # accepted sells not yet confirmed filled

    def sells_filled(buys_left: int) -> bool:
        # said first: a silent two-minute pause invites Ctrl-C
        log_event("waiting_for_sells", n_orders=len(sold), limit_seconds=SELL_FILL_WAIT_SECONDS)
        try:
            unfilled = unfilled_sells(broker, sold)
        except BaseException as e:  # Ctrl-C or a bug: say what was left undone, then let it stop the run
            log_event("alert", message=f"wait for sells interrupted ({type(e).__name__}): {buys_left} buy order(s) not "
                      "sent, rebalance not recorded, sells may still be working (see RUNBOOK.md)")
            raise
        if unfilled:
            log_event("alert", message=f"sell(s) not filled: {', '.join(unfilled)}; not sending the {buys_left} buy "
                      "order(s), and the rebalance is not recorded as done (see RUNBOOK.md)")
            return False
        log_event("sells_filled", n_orders=len(sold))
        sold.clear()
        return True

    for i, o in enumerate(orders):
        if sell_failed and o.side == "buy":  # the cash and the room the sale was to free are not there
            log_event("alert", message=f"a sell failed: not sending the {len(orders) - i} buy order(s)")
            return False
        # before `refusal`: the wait takes time, so the cutoff and the date must be checked after it
        if wait_for_sells and o.side == "buy" and sold and not sells_filled(len(orders) - i):
            return False
        why = refusal()
        if why is None and i == 0 and before_first_send:
            undo = before_first_send()  # writes state, which can take long: ask again right before the order goes out
            why = refusal()
            if why is not None:
                try:
                    undo()  # no order was sent, so the day is not used up
                except Exception as e:  # the marker stays saved: the safe side, but say so
                    log_event("error", where="undo_attempt", error=repr(e))
                    why += f" (the day stays used: it could not be given back: {e!r})"
        if why is not None:
            log_event("alert", message=f"not submitting: {why}; {i} of {len(orders)} orders were attempted")
            return False
        try:
            reply = broker.submit_market_order(o)
            log_event("order_submitted", **reply)
        except Exception as e:  # keep going (but no buys after a failed sell); every failure is logged and alerted
            all_ok = False
            sell_failed = sell_failed or o.side == "sell"
            log_event("error", where="submit", order=asdict(o), error=repr(e))
            log_event("alert", message=f"order failed: {o.client_order_id}")
        else:
            if o.side == "sell":
                sold.append(reply)
    if wait_for_sells and all_ok and sold:  # sells only: not done until they fill
        return sells_filled(0)
    return all_ok


def run(broker: Broker, submit: bool, now: datetime | None = None) -> None:
    today = pd.Timestamp((now or datetime.now(ET)).date())
    tag = today.strftime("%Y%m%d")

    def date_changed() -> bool:
        return (now or datetime.now(ET)).date() != today.date()

    require_account(broker, ACCOUNT_ENV, TREND_ACCOUNT_ENV)
    with only_run(STATE_FILE) as locked:
        _run_once(broker, submit, today, tag, locked, date_changed)


def _run_once(broker: Broker, submit: bool, today: pd.Timestamp, tag: str, locked: bool,
              date_changed: Callable[[], bool]) -> None:
    state = read_state(STATE_FILE, load_state)
    log_event("run_start", mode="submit" if submit else "dry_run", broker=type(broker).__name__, params=PARAMS,
              limits=asdict(LIMITS))
    try:
        positions = broker.positions()
        if BENCHMARK in positions:  # momentum never holds it: this is probably the trend account
            log_event("alert", message=f"{BENCHMARK} held in the momentum account; is it the wrong account? aborting")
            return
        equity = broker.last_close_equity()

        # The kill switch needs only the broker, so it runs before anything that can fail on market or order data.
        ks = kill_switch_from_state(state)
        if state.get("last_kill_check") != today.date().isoformat():
            ks.update(equity, False)  # the trend flag only matters for automatic re-arm, which is off
            state["kill"], state["last_kill_check"] = kill_switch_to_state(ks), today.date().isoformat()
            if may_save(state, locked):
                try:
                    save_state(state)  # now: a killed process skips `finally`, and the later downloads can hang
                except OSError as e:
                    if not ks.killed:  # trading on unsaved state could repeat orders on the next run
                        raise
                    log_event("alert", message=f"could not save the kill state: {e!r}; liquidating anyway")
        if not may_save(state, locked):
            refuse_without_lock()
        if ks.killed:
            log_event("alert", message=f"KILL SWITCH active: equity {equity:,.0f}, peak {ks.peak:,.0f}, limit "
                      f"{LIMITS.kill_drawdown:.0%}. Manual review + --reset-kill-switch required.")
            if positions:
                submit_all(broker, liquidation_orders(positions, tag), submit, liquidation=True)

        log_order_updates(broker, state, today)

        stocks, eligible = load_universe("pit", refresh=True)
        stocks, eligible = completed_bars(stocks, today), completed_bars(eligible, today)
        bench = completed_bars(load_prices([BENCHMARK], refresh=True)[BENCHMARK].ffill(), today)
        last_bar = stocks.index[-1]
        if (today - last_bar).days > MAX_DATA_AGE_DAYS:
            log_event("alert", message=f"stale data: last bar {last_bar.date()}; aborting")
            return
        if len(bench) < LIMITS.trend_window or bench.index[-1] != last_bar:
            ends = bench.index[-1].date() if len(bench) else None
            log_event("alert", message=f"unusable {BENCHMARK} history: {len(bench)} rows ending {ends}, need "
                      f"{LIMITS.trend_window} ending {last_bar.date()}; aborting")
            return
        trend = trend_ok(bench, LIMITS.trend_window)
        log_event("account", last_close_equity=equity, positions=positions, last_bar=last_bar.date(),
                  benchmark_above_trend=bool(trend.iloc[-1]))

        if ks.killed:
            if not positions:
                log_event("killed", message="kill switch active, holding cash until manual reset")
            return

        month = today.strftime("%Y-%m")
        if state.get("last_rebalance_month") == month:
            log_event("no_rebalance", message=f"already rebalanced for {month}")
            return
        if submit and state.get("last_submit_day") == today.date().isoformat():
            log_event("alert", message="not submitting: a rebalance order was already attempted today. Check the "
                      "dashboard, and see RUNBOOK.md 'Failed or unfilled orders'")
            return
        if missing_last_session(broker, today, last_bar):
            return
        signal_day = previous_month_end(stocks.index, today)
        if signal_day is None:
            log_event("alert", message="no price data before this month; aborting")
            return
        history = len(bench.loc[:signal_day])
        if signal_day not in bench.index or history < LIMITS.trend_window:
            log_event("alert", message=f"unusable {BENCHMARK} history: {history} rows through the signal day "
                      f"{signal_day.date()}, need {LIMITS.trend_window} including it; aborting")
            return
        mismatch = mismatched_days(stocks.index, bench.index, signal_day)
        if mismatch:
            log_event("alert", message=f"stock and {BENCHMARK} trading days differ: {mismatch}; aborting, "
                      "re-run to download again")
            return
        unpriced = unpriced_members([signal_day, last_bar])
        if unpriced:
            log_event("alert", message=f"no price for {unpriced} on {signal_day.date()} or {last_bar.date()}; "
                      "aborting, re-run to download again")
            return
        if history_is_incomplete(stocks.index, eligible, signal_day):
            return
        raw = targets_from_signal_day(stocks, signal_day, eligible=eligible, **PARAMS)
        if raw is None:
            log_event("alert", message=f"no valid signal on {signal_day.date()}")
            return
        allowed, fired = apply_limits(raw, symbol_groups(stocks.columns), LIMITS, bool(trend.loc[signal_day]))
        log_event("signal", signal_day=signal_day.date(), targets={s: round(w, 4) for s, w in raw[raw > 0].items()})
        log_event("risk", fired=fired, gross=round(float(allowed.sum()), 4),
                  targets={s: round(w, 4) for s, w in allowed[allowed > 0].items()})
        stale = unpriced_symbols(list(allowed[allowed > 0].index), last_bar)
        if stale:
            log_event("alert", message=f"no price for target {stale} on {last_bar.date()}; aborting")
            return
        orders = plan_orders(allowed, positions, stocks.loc[last_bar], equity, tag)
        if submit:  # fail before trading: unrecorded orders would be planned again
            save_state(state)
            log_event("pre_submit", required=True, n_orders=len(orders))
        all_ok = submit_all(broker, orders, submit, lambda: record_attempt(state, today, save_state), date_changed,
                            wait_for_sells=True)
        if all_ok and submit:
            state["last_rebalance_month"] = month
    except Exception as e:
        log_event("error", where="run", error=repr(e))
        log_event("alert", message=f"run failed: {e!r}")
        raise
    finally:
        # No kill check yet: saving would only turn a missing file into a blank one and silence its alert.
        if may_save(state, locked) and state["kill"] is not None:
            save_state(state)
        log_event("run_end")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--submit", action="store_true", help="submit orders to the Alpaca PAPER account")
    ap.add_argument("--offline", action="store_true", help="no broker: simulated $100k empty account")
    ap.add_argument("--reset-kill-switch", action="store_true", help="manual re-arm after reviewing a kill event")
    args = ap.parse_args()
    if args.offline and args.submit:
        ap.error("--offline cannot submit")
    if args.offline:  # never let simulated equity touch the real kill-switch state or logs
        global STATE_FILE, LOG_DIR
        STATE_FILE, LOG_DIR = ROOT / "state" / "offline_state.json", ROOT / "logs" / "offline"
    broker: Broker = PaperSimBroker() if args.offline else AlpacaPaperBroker()

    if args.reset_kill_switch:
        require_account(broker, ACCOUNT_ENV, TREND_ACCOUNT_ENV)
        with only_run(STATE_FILE) as locked:
            if not locked:
                refuse_without_lock()
            state = read_state(STATE_FILE, load_state)
            ks = kill_switch_from_state(state)
            refuse_unless_killed(ks)
            ks.reset(broker.last_close_equity())
            state["kill"] = kill_switch_to_state(ks)
            save_state(state)
            log_event("manual_reset", new_peak=ks.peak)
        return
    run(broker, submit=args.submit)


if __name__ == "__main__":
    main()
