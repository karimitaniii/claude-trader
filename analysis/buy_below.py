"""Buy more while QQQ is below its 200-day average (tested 2026-12-01; research only, not used by live.py).

Rule: 50% invested above the average, up to 100% below it: the live sell-off rule turned around, no leverage.
Rules and pass mark were pre-registered in DECISIONS.md. Run: python -m analysis.buy_below
"""
from __future__ import annotations

from dataclasses import replace

import numpy as np
import pandas as pd
import yfinance as yf

from analysis.common import REARMED_RULES, Runs, build_runs, completed_bars
from analysis.edge_test import bootstrap
from analysis.qqq_trend import overlay_returns, positions, trend_returns
from backtest import FEES, INIT_CASH, SLIPPAGE, align_rf, metrics, simulate
from data import BENCHMARK, load_prices
from risk import NO_LIMITS, RiskLimits, apply_limits, run_with_risk, trend_ok

ABOVE_GROSS = 0.50
WINDOW = 200
LONG_START = "1999-03-10"  # QQQ's first day


def dip_targets(
    targets: pd.DataFrame, groups: pd.Series, bench: pd.Series, limits: RiskLimits, window: int = WINDOW
) -> pd.DataFrame:
    """Apply the caps in `limits` to each order row, then cut to ABOVE_GROSS if the previous close was above trend."""
    above = trend_ok(bench.reindex(targets.index).ffill(), window).shift(1, fill_value=True)
    out = targets.copy()
    for day in targets.index[targets.notna().any(axis=1)]:
        w, _ = apply_limits(targets.loc[day], groups, limits)
        if above.loc[day] and w.sum() > ABOVE_GROSS:
            w *= ABOVE_GROSS / w.sum()
        out.loc[day] = w
    return out


def mix_returns(bench: pd.Series, rf: pd.Series, on: pd.Series, cost: float = FEES + SLIPPAGE) -> pd.Series:
    """ABOVE_GROSS always in `bench`, the rest in `bench` while `on` is True and in T-bills otherwise.

    shortcut: the daily rebalancing between the two parts is free; add its cost if a result ever gets close.
    """
    switched, _ = overlay_returns(bench, on, rf, cost)
    return ABOVE_GROSS * bench.pct_change() + (1 - ABOVE_GROSS) * switched


def qqq_rows(bench: pd.Series, rf: pd.Series, cost: float) -> tuple[dict, dict]:
    above = trend_ok(bench, WINDOW)
    returns = {
        "QQQ buy and hold": bench.pct_change(),
        "QQQ 200d trend (100/0)": trend_returns(bench, rf, WINDOW, cost)[0],
        "QQQ less below (100/50)": mix_returns(bench, rf, above, cost),
        "QQQ more below (50/100)": mix_returns(bench, rf, ~above, cost),
    }
    gross = {
        "QQQ buy and hold": pd.Series(1.0, index=bench.index),
        "QQQ 200d trend (100/0)": positions(above)[1],
        "QQQ less below (100/50)": ABOVE_GROSS + (1 - ABOVE_GROSS) * positions(above)[1],
        "QQQ more below (50/100)": ABOVE_GROSS + (1 - ABOVE_GROSS) * positions(~above)[1],
    }
    return returns, gross


def momentum_rows(runs: Runs, slippage: float) -> tuple[dict, dict, dict]:
    armed_dip = replace(REARMED_RULES, selloff_gross=1.0)
    variants = {
        "Mom + risk: less below (live)": (runs.weights, REARMED_RULES),
        "Mom + risk: more below": (dip_targets(runs.weights, runs.groups, runs.bench, armed_dip), armed_dip),
        "Mom + risk: no sell-off rule": (runs.weights, armed_dip),
        "Mom rule alone: less below": (runs.weights, replace(NO_LIMITS, selloff_gross=ABOVE_GROSS)),
        "Mom rule alone: more below": (dip_targets(runs.weights, runs.groups, runs.bench, NO_LIMITS), NO_LIMITS),
        "Mom no risk layer": (runs.weights, NO_LIMITS),
    }
    returns, gross, kills = {}, {}, {}
    for name, (targets, limits) in variants.items():
        run = run_with_risk(runs.close, targets, runs.groups, runs.bench, limits, FEES + slippage, INIT_CASH)
        pf = simulate(runs.close, run.orders, FEES, slippage)
        returns[name] = pf.returns()
        gross[name] = pf.asset_value(group_by=False).sum(axis=1) / pf.value()
        kills[name] = int((run.events["rule"] == "kill").sum()) if len(run.events) else 0
    return returns, gross, kills


def table(returns: dict, gross: dict, rf: pd.Series, start: pd.Timestamp | str, years: tuple[str, ...]) -> pd.DataFrame:
    rows = {}
    for name, full in returns.items():
        r = full.loc[start:]
        m = metrics(r, rf)
        row = {"CAGR": m["CAGR"], "Vol": m["Volatility"], "Sharpe": m["Sharpe (excess)"], "MaxDD": m["Max drawdown"]}
        row.update({y: (1 + r.loc[y]).prod() - 1 for y in years})
        row["Avg invested"] = gross[name].loc[start:].mean()
        row["$100k ->"] = f"{(1 + r).prod() * INIT_CASH:,.0f}"
        rows[name] = row
    return pd.DataFrame(rows).T


def long_history() -> tuple[pd.Series, pd.Series]:
    bench = completed_bars(load_prices([BENCHMARK], start=LONG_START)[BENCHMARK].ffill())
    # downloaded here, not via load_risk_free, whose cache is not keyed by start date
    irx = yf.download("^IRX", start=LONG_START, auto_adjust=True, progress=False)["Close"].squeeze().dropna()
    return bench, completed_bars(irx) / 100 / 252


def main() -> None:
    pd.set_option("display.width", 200)
    fmt = lambda v: v if isinstance(v, str) else f"{v:.3f}"
    runs = build_runs()
    for bps in (5, 20):
        slip = bps / 1e4
        q_ret, q_gross = qqq_rows(runs.bench, runs.rf, FEES + slip)
        m_ret, m_gross, kills = momentum_rows(runs, slip)
        print(f"\n=== {runs.start.date()}..{runs.returns.index[-1].date()}, fees 5 bps, slippage {bps} bps ===")
        out = table({**q_ret, **m_ret}, {**q_gross, **m_gross}, runs.rf, runs.start, ("2018", "2020", "2022"))
        print(out.map(fmt).to_string())
        print("Kill-switch events:", kills)
        if bps == 5:
            for more, less in (("QQQ more below (50/100)", "QQQ less below (100/50)"),
                               ("Mom + risk: more below", "Mom + risk: less below (live)")):
                both = {**q_ret, **m_ret}
                pair = pd.DataFrame({"more": both[more], "less": both[less]}).loc[runs.start:]
                boot = bootstrap(pair.sub(align_rf(runs.rf, pair.index), axis=0))
                diff = boot["more"] - boot["less"]
                print(f"Paired Sharpe diff, {more} minus {less}: CI [{np.percentile(diff, 2.5):.2f}, "
                      f"{np.percentile(diff, 97.5):.2f}], P>0 {(diff > 0).mean():.2f}")

    bench, rf = long_history()
    q_ret, q_gross = qqq_rows(bench, rf, FEES + SLIPPAGE)
    for start, end in (("2000-01-01", None), ("2000-01-01", "2002-12-31"), ("2008-01-01", "2009-03-09")):
        cut = {k: v.loc[:end] for k, v in q_ret.items()}
        out = table(cut, q_gross, rf, start, ())
        print(f"\n=== Sensitivity, QQQ only, {start}..{end or bench.index[-1].date()}, slippage 5 bps ===")
        if end:  # short windows: total return is readable, annualized figures are not
            out["Total return"] = [(1 + v.loc[start:]).prod() - 1 for v in cut.values()]
            out = out[["Total return", "MaxDD", "Avg invested"]]
        print(out.map(fmt).to_string())


if __name__ == "__main__":
    main()
