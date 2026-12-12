"""Idea 1, V1: post-earnings drift in small and mid caps, as written in DECISIONS.md. Development data only.

Signals use data up to the close of the reaction day d and buy at the close of d+1. Order costs use spread,
volatility and dollar volume as of the session before the order.
"""
from __future__ import annotations

import math
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import edgar  # noqa: E402
import us_universe as uu  # noqa: E402
from data import load_prices, load_risk_free  # noqa: E402
from factors import alpha_regression, load_factors  # noqa: E402
from risk import KillSwitch, RiskLimits, apply_limits, trend_ok  # noqa: E402

DATA_START = "2008-01-01"
DEV_START = "2009-01-01"
DEV_END = edgar.DEVELOPMENT_END
END_EXCLUSIVE = "2023-01-01"  # yfinance's `end` is exclusive

LARGE_CAPS_LEFT_OUT = 500
MIN_GAP_DAYS = 45            # an announcement this close to the company's previous one is ignored
LOOKBACK_SESSIONS = 63
TOP_QUANTILE = 0.90
HOLD_SESSIONS = 40
POSITION_WEIGHT = 0.05
MAX_POSITIONS = 20
START_EQUITY = 10_000.0      # the account size capacity is tested at
MAX_ADV_SHARE = 0.01

ESTIMATE_WINDOW = 20         # sessions for the spread and volatility estimates
MIN_HALF_SPREAD = 0.0005
IMPACT_COEFFICIENT = 1.0     # impact = coefficient x daily volatility x sqrt(order / average dollar volume)
SEC_FEE_RATE = 0.00003       # per dollar sold; at or above every rate charged 2009-2022
TAF_USD_PER_SHARE = 0.000166


@dataclass(frozen=True)
class Market:
    """Date x symbol frames, all on the same sessions and columns."""
    close: pd.DataFrame        # adjusted close
    adv: pd.DataFrame          # 20-day mean dollar volume
    eligible: pd.DataFrame     # small or mid cap that passes the liquidity floor at that close
    half_spread: pd.DataFrame
    volatility: pd.DataFrame   # daily
    raw_close: pd.DataFrame    # price as traded


def corwin_schultz_half_spread(high: pd.DataFrame, low: pd.DataFrame, close: pd.DataFrame) -> pd.DataFrame:
    """Half the Corwin-Schultz (2012) spread estimate: two-day estimates with their overnight adjustment, negative
    ones set to zero, averaged over ESTIMATE_WINDOW sessions, floored at MIN_HALF_SPREAD."""
    previous = close.shift(1)
    shift = (previous - low).clip(upper=0) + (previous - high).clip(lower=0)  # move today's range back over a gap
    high_t, low_t = high + shift, low + shift
    squared = np.log(high / low) ** 2
    beta = np.log(high_t / low_t) ** 2 + squared.shift(1)
    two_day_high = np.maximum(high_t, high.shift(1))
    two_day_low = np.minimum(low_t, low.shift(1))
    gamma = np.log(two_day_high / two_day_low) ** 2
    k = 3 - 2 * math.sqrt(2)
    alpha = (np.sqrt(2 * beta) - np.sqrt(beta)) / k - np.sqrt(gamma / k)
    spread = (2 * np.expm1(alpha) / (1 + np.exp(alpha))).clip(lower=0)
    return (spread.rolling(ESTIMATE_WINDOW, min_periods=1).mean() / 2).fillna(0).clip(lower=MIN_HALF_SPREAD)


def build_market(close: pd.DataFrame, high: pd.DataFrame, low: pd.DataFrame, split_close: pd.DataFrame,
                 raw_close: pd.DataFrame, dollar_volume: pd.DataFrame,
                 left_out: int = LARGE_CAPS_LEFT_OUT) -> Market:
    """`close` is split- and dividend-adjusted; `high`, `low`, `split_close` are split-adjusted only."""
    # Yahoo's dividend adjustment turns a few series zero or negative. The adjustment is applied backwards, so the
    # whole series is wrong, not only the days after the first bad value
    close = close.mask(close.le(0).any(), axis=1)
    high, low = high.where(low > 0), low.where(low > 0)
    adv = dollar_volume.rolling(uu.DOLLAR_VOLUME_WINDOW_DAYS, min_periods=uu.DOLLAR_VOLUME_WINDOW_DAYS).mean()
    small = adv.rank(axis=1, ascending=False, method="first") > left_out
    returns = close / close.shift(1) - 1
    return Market(
        close=close,
        adv=adv,
        eligible=uu.liquid_mask(raw_close, dollar_volume) & small,
        half_spread=corwin_schultz_half_spread(high, low, split_close),
        volatility=returns.rolling(ESTIMATE_WINDOW, min_periods=2).std(),
        raw_close=raw_close,
    )


def reactions(events: pd.DataFrame, cik_symbols: dict[int, list[str]], market: Market,
              qqq: pd.Series) -> pd.DataFrame:
    """One row per announcement that counts: cik, symbol, day (position of the reaction day in the sessions) and
    reaction (stock minus QQQ return over the two sessions ending on the reaction day)."""
    sessions = market.close.index
    events = events.sort_values(["cik", "accepted"])
    local_date = events["accepted"].dt.tz_convert("America/New_York").dt.tz_localize(None).dt.normalize()
    gap = local_date.groupby(events["cik"]).diff().dt.days
    events = events[~(gap <= MIN_GAP_DAYS)]
    days = edgar.reaction_day(events["accepted"], sessions)

    column = {s: i for i, s in enumerate(market.close.columns)}
    close, adv, eligible = market.close.to_numpy(), market.adv.to_numpy(), market.eligible.to_numpy()
    bench = qqq.reindex(sessions).to_numpy()
    rows = []
    for cik, day in zip(events["cik"], days):
        if pd.isna(day):
            continue
        d = sessions.get_loc(day)
        traded = [s for s in cik_symbols.get(cik, []) if s in column and np.isfinite(adv[d, column[s]])]
        if d < 2 or not traded:
            continue
        symbol = max(traded, key=lambda s: adv[d, column[s]])  # one share class: the most traded
        j = column[symbol]
        if not eligible[d, j]:
            continue
        value = close[d, j] / close[d - 2, j] - bench[d] / bench[d - 2]
        if np.isfinite(value):
            rows.append((cik, symbol, d, value))
    return pd.DataFrame(rows, columns=["cik", "symbol", "day", "reaction"])


def signals(found: pd.DataFrame) -> pd.DataFrame:
    """Reactions at or above the 90th percentile of those in the LOOKBACK_SESSIONS before their own day. None until
    that many sessions of reactions exist."""
    if found.empty:
        return found
    days, values = found["day"].to_numpy(), found["reaction"].to_numpy()
    order = np.argsort(days, kind="stable")
    days, values = days[order], values[order]
    keep = np.zeros(len(days), dtype=bool)
    for i, d in enumerate(days):
        if d - days[0] < LOOKBACK_SESSIONS:
            continue
        window = values[np.searchsorted(days, d - LOOKBACK_SESSIONS):np.searchsorted(days, d)]
        keep[i] = window.size > 0 and values[i] >= np.quantile(window, TOP_QUANTILE)
    return found.iloc[order[keep]].reset_index(drop=True)


@dataclass
class Result:
    equity: pd.Series
    trades: pd.DataFrame  # one row per entry: symbol, entry, exit (NaT if still open), net_return, cost_rate
    skipped: dict[str, int]
    killed_on: pd.Timestamp | None


def simulate(market: Market, picked: pd.DataFrame, qqq: pd.Series, rf: pd.Series, start: str = DEV_START,
             cost_multiplier: float = 1.0, limits: RiskLimits | None = None) -> Result:
    """Walk forward one close at a time. `picked` is the output of `signals`; `limits` adds the risk layer."""
    sessions = market.close.index
    column = {s: i for i, s in enumerate(market.close.columns)}
    close = market.close.to_numpy()
    marks = market.close.ffill().to_numpy()
    adv, half = market.adv.to_numpy(), market.half_spread.to_numpy()
    vol, raw = market.volatility.to_numpy(), market.raw_close.to_numpy()
    interest = rf.reindex(sessions).ffill().fillna(0).to_numpy()
    trend = trend_ok(qqq.reindex(sessions), limits.trend_window).to_numpy() if limits else None
    switch = KillSwitch(limits) if limits else None

    pending: dict[int, list[tuple[float, int, str]]] = {}
    for row in picked.itertuples():
        pending.setdefault(row.day + 1, []).append((row.reaction, row.cik, row.symbol))

    first = sessions.searchsorted(pd.Timestamp(start))
    cash = START_EQUITY
    held: dict[str, dict] = {}  # symbol -> shares, cik, exit_day, paid, trade
    trades: list[dict] = []
    skipped = {"already_held": 0, "no_free_place": 0, "no_close": 0, "no_estimate": 0, "no_cash": 0, "kill_switch": 0}
    equity = []
    killed_on = None
    liquidate = False

    def cost_rate(order: float, d: int, j: int, selling: bool) -> float:
        rate = half[d, j] + IMPACT_COEFFICIENT * vol[d, j] * math.sqrt(order / adv[d, j])
        if selling:
            rate += SEC_FEE_RATE + TAF_USD_PER_SHARE / raw[d, j]
        return rate * cost_multiplier

    def sell(symbol: str, i: int, shares: float) -> None:
        nonlocal cash
        position = held[symbol]
        j = column[symbol]
        value = shares * close[i, j]
        known = i - 1
        while not (adv[known, j] > 0 and np.isfinite(raw[known, j]) and np.isfinite(vol[known, j])):
            known -= 1  # a data gap or no volume for a whole window: use the last estimate there is
        proceeds = value * (1 - cost_rate(value, known, j, selling=True))
        cash += proceeds
        share_sold = shares / position["shares"]
        position["trade"]["proceeds"] += proceeds
        position["shares"] -= shares
        if share_sold >= 1 - 1e-9:
            trade = position["trade"]
            trade["exit"] = sessions[i]
            trade["net_return"] = trade["proceeds"] / trade["paid"] - 1
            del held[symbol]

    for i in range(first, len(sessions)):
        if i > first:
            cash *= 1 + interest[i]
        held_at_signal = {p["cik"] for p in held.values()}
        traded_today = False
        # equity as of the previous close, which is all the risk layer may decide from
        value_before = cash + sum(p["shares"] * marks[i - 1, column[s]] for s, p in held.items())
        for symbol in list(held):
            if (liquidate or i >= held[symbol]["exit_day"]) and np.isfinite(close[i, column[symbol]]):
                sell(symbol, i, held[symbol]["shares"])
                traded_today = True
        value = cash + sum(p["shares"] * marks[i, column[s]] for s, p in held.items())

        buys = []
        for reaction, cik, symbol in sorted(pending.get(i, []), reverse=True):
            if switch is not None and switch.killed:
                skipped["kill_switch"] += 1
            elif cik in held_at_signal or cik in {b[0] for b in buys}:
                skipped["already_held"] += 1
            elif len(held) + len(buys) >= MAX_POSITIONS:
                skipped["no_free_place"] += 1
            elif not np.isfinite(close[i, column[symbol]]):
                skipped["no_close"] += 1
            elif not np.isfinite(vol[i - 1, column[symbol]]):
                skipped["no_estimate"] += 1  # no volatility means no impact cost, so no order
            else:
                j = column[symbol]
                buys.append((cik, symbol, min(POSITION_WEIGHT * value, MAX_ADV_SHARE * adv[i - 1, j])))

        if limits is not None and (buys or traded_today):
            # the whole book goes through the limits, as risk.run_with_risk does on a rebalance
            wanted = {s: p["shares"] * marks[i - 1, column[s]] / value_before for s, p in held.items()}
            stuck = {s: wanted[s] for s in wanted if not np.isfinite(close[i, column[s]])}
            wanted.update({s: 0.0 for s in stuck})
            # previous-close equity as for the holdings; only an order held down by the ADV cap depends on it
            requested = {symbol: min(POSITION_WEIGHT, MAX_ADV_SHARE * adv[i - 1, column[symbol]] / value_before)
                         for _, symbol, _ in buys}
            wanted.update(requested)
            names = pd.Series(wanted, dtype=float)
            allowed, _ = apply_limits(names, pd.Series("all", index=names.index), limits, bool(trend[i - 1]),
                                      pd.Series(stuck, dtype=float))
            for symbol in list(held):
                if symbol not in stuck and allowed[symbol] < wanted[symbol] - 1e-9:
                    sell(symbol, i, held[symbol]["shares"] * (1 - allowed[symbol] / wanted[symbol]))
            buys = [(cik, symbol, amount * allowed[symbol] / requested[symbol]) for cik, symbol, amount in buys]

        for cik, symbol, amount in buys:
            j = column[symbol]
            # never borrow: the order and its cost must fit in cash
            amount = min(amount, cash / (1 + cost_rate(amount, i - 1, j, selling=False)))
            if amount <= 1e-9:
                skipped["no_cash"] += 1
                continue
            paid = amount * (1 + cost_rate(amount, i - 1, j, selling=False))
            cash -= paid
            trade = {"symbol": symbol, "entry": sessions[i], "exit": pd.NaT, "net_return": np.nan, "paid": paid,
                     "proceeds": 0.0, "cost_rate": paid / amount - 1}
            trades.append(trade)
            held[symbol] = {"shares": amount / close[i, j], "cik": cik, "exit_day": i + HOLD_SESSIONS,
                            "trade": trade}

        total = cash + sum(p["shares"] * marks[i, column[s]] for s, p in held.items())
        equity.append(total)
        if switch is not None:
            liquidate = liquidate and bool(held)
            if switch.update(total, bool(trend[i])) == "kill":
                liquidate, killed_on = True, sessions[i]

    frame = pd.DataFrame(trades, columns=["symbol", "entry", "exit", "net_return", "paid", "proceeds", "cost_rate"])
    return Result(pd.Series(equity, index=sessions[first:]), frame, skipped, killed_on)


def deflated_sharpe(excess: pd.Series) -> float:
    """Bailey and Lopez de Prado's deflated Sharpe ratio for one variant: with nothing else tried the benchmark
    Sharpe is zero, so it is the probability that the true Sharpe is positive, allowing for skew and fat tails."""
    sharpe = excess.mean() / excess.std()
    variance = 1 - excess.skew() * sharpe + (excess.kurt() + 2) / 4 * sharpe ** 2  # pandas kurt is excess kurtosis
    z = sharpe * math.sqrt(len(excess) - 1) / math.sqrt(variance)
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def evaluate(result: Result, qqq: pd.Series, rf: pd.Series, factors: pd.DataFrame) -> dict:
    # from the starting cash, so that the first session's costs count
    returns = result.equity / result.equity.shift(1, fill_value=START_EQUITY) - 1
    daily_rf = rf.reindex(result.equity.index).ffill().fillna(0)
    bench = (qqq / qqq.shift(1) - 1).reindex(returns.index)
    fit = alpha_regression(returns, bench, daily_rf.reindex(returns.index), factors)
    thirds = [alpha_regression(returns.iloc[part], bench, daily_rf, factors)
              for part in np.array_split(np.arange(len(returns)), 3)]
    years = len(returns) / 252
    drawdown = result.equity / result.equity.cummax().clip(lower=START_EQUITY) - 1
    closed = result.trades.dropna(subset=["net_return"])
    return {
        "fit": fit,
        "thirds": thirds,
        "dsr": deflated_sharpe(returns - daily_rf.reindex(returns.index)),
        "trades": len(result.trades),
        "cagr": (result.equity.iloc[-1] / START_EQUITY) ** (1 / years) - 1,
        "qqq_cagr": float((1 + bench).prod() ** (1 / years) - 1),
        "max_drawdown": float(drawdown.min()),
        "mean_trade": float(closed["net_return"].mean()),
        "win_rate": float((closed["net_return"] > 0).mean()),
        "entry_cost": float(result.trades["cost_rate"].mean()),
    }


def report(name: str, result: Result, stats: dict) -> None:
    fit = stats["fit"]
    print(f"\n== {name} ==")
    print(f"{fit.start.date()} to {fit.end.date()}, {fit.n_obs} days ({fit.unused_days} unused), {fit.lags} lags")
    print(f"alpha {fit.alpha_annual:+.2%} a year, t = {fit.alpha_t:+.2f}, R^2 {fit.r_squared:.2f}")
    print("betas", {k: round(v, 2) for k, v in fit.betas.items()})
    for part in stats["thirds"]:
        print(f"  {part.start.date()} to {part.end.date()}: alpha {part.alpha_annual:+.2%}, t = {part.alpha_t:+.2f}")
    print(f"deflated Sharpe {stats['dsr']:.3f}, trades {stats['trades']}")
    print(f"return a year {stats['cagr']:+.2%} (QQQ {stats['qqq_cagr']:+.2%}), worst drop {stats['max_drawdown']:.1%}, "
          f"final equity ${result.equity.iloc[-1]:,.0f}")
    print(f"mean trade {stats['mean_trade']:+.2%} net, {stats['win_rate']:.1%} winners, "
          f"mean entry cost {stats['entry_cost'] * 1e4:.1f} bps")
    print("skipped signals", result.skipped, "| kill switch:", result.killed_on)


def pass_bar(plain: dict, doubled: dict) -> list[tuple[str, str, bool]]:
    fit = plain["fit"]
    positive = sum(part.alpha_annual > 0 for part in plain["thirds"])
    return [
        ("alpha t >= 3", f"{fit.alpha_t:+.2f}", fit.alpha_t >= 3),
        ("alpha >= 3% a year", f"{fit.alpha_annual:+.2%}", fit.alpha_annual >= 0.03),
        ("deflated Sharpe >= 0.95", f"{plain['dsr']:.3f}", plain["dsr"] >= 0.95),
        ("200+ trades", str(plain["trades"]), plain["trades"] >= 200),
        ("alpha positive in 2 of 3 sub-periods", f"{positive} of 3", positive >= 2),
        ("alpha positive at double costs", f"{doubled['fit'].alpha_annual:+.2%}", doubled["fit"].alpha_annual > 0),
    ]


def load_inputs() -> tuple[Market, pd.DataFrame, dict[int, list[str]], pd.Series, pd.Series, pd.DataFrame]:
    """Everything the run needs, cut at DEV_END so the holdout is never used."""
    symbols = list(uu.load_listings()["symbol"])
    cik_map = edgar.load_cik_map()
    raw_close, dollar_volume = uu.load_liquidity_inputs(symbols)
    raw_close, dollar_volume = raw_close.loc[:DEV_END], dollar_volume.loc[:DEV_END]
    field = {name: uu.load_field(symbols, name).reindex(raw_close.index)
             for name in ("Adj Close", "High", "Low", "Close")}
    market = build_market(field["Adj Close"], field["High"], field["Low"], field["Close"], raw_close, dollar_volume)

    cik_symbols: dict[int, list[str]] = {}
    for symbol in symbols:
        if symbol in cik_map:
            cik_symbols.setdefault(cik_map[symbol], []).append(symbol)
    cached = [c for c in sorted(cik_symbols) if edgar._path("filings", c).exists()]
    print(f"{len(symbols)} symbols, {len(cached)} of {len(cik_symbols)} companies with EDGAR data")
    if len(cached) < len(cik_symbols):
        raise ValueError(f"{len(cik_symbols) - len(cached)} companies have no EDGAR filings cached; "
                         "run analysis/edgar_download.py")
    events = edgar.load_announcements(cached)

    qqq = load_prices(["QQQ"], start=DATA_START, end=END_EXCLUSIVE)["QQQ"].loc[:DEV_END]
    rf = load_risk_free(start=DATA_START, end=END_EXCLUSIVE, refresh=True).loc[:DEV_END]
    factors = load_factors().loc[:DEV_END]
    missing = market.close.index.difference(qqq.dropna().index)
    if len(missing):
        raise ValueError(f"QQQ lacks {len(missing)} sessions, first {missing[0].date()}")
    return market, events, cik_symbols, qqq, rf, factors


def main() -> None:
    market, events, cik_symbols, qqq, rf, factors = load_inputs()
    found = reactions(events, cik_symbols, market, qqq)
    picked = signals(found)
    print(f"{len(events)} announcements, {len(found)} universe reactions, {len(picked)} signals")

    runs = {
        "plain rule": simulate(market, picked, qqq, rf),
        "double costs": simulate(market, picked, qqq, rf, cost_multiplier=2.0),
        "with risk.py limits (not a candidate)": simulate(market, picked, qqq, rf, limits=RiskLimits()),
    }
    stats = {name: evaluate(run, qqq, rf, factors) for name, run in runs.items()}
    for name, run in runs.items():
        report(name, run, stats[name])
    print("\n== pass bar ==")
    for item, number, passed in pass_bar(stats["plain rule"], stats["double costs"]):
        print(f"{'PASS' if passed else 'FAIL'}  {item}: {number}")


if __name__ == "__main__":
    main()
