# claude-trader

Goal (the user, 2026-12-03): an income plan, not a learning project. Find a real, tested edge in US stocks and
trade it. QQQ buy-and-hold is the default: a strategy gets money only if it beats QQQ after realistic costs, out of
sample, under the research standard below. If nothing passes, QQQ is the answer.

Style (agreed 2026-12-03): automated, rule-based trades that hold for days to weeks, set off by company events
(earnings, insider filings, index changes) or short-term price moves. Fundamentals and financial statements are
inputs to those events. Orders go out through the broker API, one batch a day at most (kill-switch liquidations
excepted); no one types orders into a broker app. Out of scope: intraday and high-frequency trading, and 5-10-year
judgement-based investing.

A deterministic algorithmic core makes all trading decisions; an LLM (added later) only produces structured features
or veto flags.

## Files

Planned flow: data -> signal -> risk checks -> orders -> logging. The signal and the runner do not exist yet.

- `data.py`        adjusted daily closes (yfinance -> `data_cache/close_<hash>.csv`, keyed by ticker set; empty columns
                   retried; today's unfinished bar never cached) and the 13w T-bill rate (`data_cache/irx.csv`)
- `us_universe.py` today's US-listed common stocks (Nasdaq Trader symbol directory ->
                   `universe_data/us_listings.csv`), daily OHLCV per symbol
                   (`data_cache/ohlcv/from_<start>/<SYMBOL>.csv.gz`), and the liquidity floor (`liquid_mask`: price as
                   traded >= $5, 20-day mean dollar volume >= $1M)
- `factors.py`     Ken French daily factors (FF5 + Mom, `data_cache/ff5_mom_daily.csv`; published a month or two late,
                   `load_factors(refresh=True)` for newer days) and `alpha_regression` (Newey-West t-stats)
- `edgar.py`       SEC EDGAR: earnings announcements (8-K item 2.02) and a few XBRL financials, dated by when SEC accepted
                   them (`data_cache/edgar/`); loaders stop at 2022-12-31 unless told otherwise
- `analysis/`      research scripts (`edgar_download.py`, `edgar_coverage.py`)
- `risk.py`        risk layer, separate from any strategy and able to override it: position cap 15%, optional group
                   caps, sell-off rule (QQQ < 200d average -> 50% gross), 25% drawdown kill switch with manual reset.
                   Defaults chosen in advance, not tuned
- `broker.py`      Alpaca PAPER-only wrapper (paper=True hard-coded, endpoint checked), day market orders allowed 60 to
                   15 minutes before the close; `PaperSimBroker` for offline tests
- `tests/`         pytest

## Commands

- Setup: fresh venv (Python 3.11), `pip install -r requirements.txt`
- Tests: `python -m pytest`
- Wider universe: `us_universe.refresh_listings()`, then `us_universe.download_ohlcv(load_listings()["symbol"])`
  (28 minutes for 5,002 symbols on 2026-12-03, 356 MB; resumable; `refresh=True` re-downloads everything). Loading the
  whole cache with `load_liquidity_inputs` takes about a minute

- EDGAR data: `python analysis/edgar_download.py` (resumable; needs `SEC_USER_AGENT="name email"`, which the user sets),
  then `python analysis/edgar_coverage.py`

## Non-negotiable rules

1. **No look-ahead.** Signals use data up to the close of day t and trade no earlier than t+1.
2. **Costs always on.** Never report a backtest without fees and slippage.
3. **LLM never decides size or places orders.** It may only emit structured features
   (sentiment, guidance up/down, event flags) or veto flags consumed by deterministic code.
4. **Risk layer is separate from the strategy** (position caps, total exposure, max-drawdown
   kill switch) and must be able to override the strategy.
5. **Paper trading only** (Alpaca paper account) until I explicitly say otherwise.
   Never place live orders, and never add code paths that default to live.
6. **Secrets** (API keys) come from environment variables. Never commit or print them.
7. Keep changes small and runnable; report results honestly, including when a change makes things worse.

## Roadmap

1. Done: research standard (below); `us_universe.py`; `factors.py`.
2. **EDGAR data**, with idea 1. Free sources: SEC EDGAR (filings, Form 4, XBRL financials, earnings dates), yfinance,
   Ken French's library. Paid data: not before a few months from 2026-12-03, up to $50/month, and only once a free
   source is shown to be the binding gap (main candidate: price history that includes delisted companies; vendors and
   prices unchecked).
3. **Cost model by liquidity**, as set in the research standard.
4. **Ideas, one at a time**, each first as a research script in `analysis/`:
   1. Post-earnings announcement drift in small and mid caps.
   2. Insider buying (Form 4), especially several insiders buying at the same small company.
   3. Index addition and deletion effects.
   4. Short-term reversal in less liquid names.
   Each passes the research standard before it gets a paper runner, and paper trading before any real money.
5. Later, under the same standard: macroeconomic data, machine learning, an LLM reading financial statements and
   transcripts (log its outputs live to avoid training-data look-ahead), politicians' trading disclosures.

When an idea needs a runner, start from the order-safety code in the git tag `old-strategies-final` (`live.py`:
wrong-account check, one batch a day, buys only after sells fill, state saving; `RUNBOOK.md`).

## Research standard (agreed with the user 2026-12-03)

In full in `DECISIONS.md`; changing a value needs the user's OK. In short: alpha after costs over QQQ plus the
Fama-French five factors and momentum; development data 2009-2022, holdout 2023 on, opened once per idea; pass on
development with alpha t >= 3, >= 3% a year, deflated Sharpe >= 0.95, 200+ trades, 2 of 3 sub-periods and double
costs; pass on the holdout with alpha t >= 2; at most 20 variants per idea; costs from spread, impact, borrow and
fees; price >= $5, $1M+ daily dollar volume, capacity tested at $10k; a pass on free data is provisional until
re-tested with delisted companies; paper-trade 3 months and 50 trades before any real money.

## Known limitations

- The universe is today's listings only: companies delisted or acquired since are missing, so early years hold only
  survivors (in a 43-name sample on 2026-12-03, 16% passed the liquidity floor in mid-2009 vs 60% now). Results on it
  are provisional (research standard item 9).
- Open bugs in the kept code: `AUDIT-OPEN.md`.

## Status (2026-12-09)

- The old strategies were removed (see `DECISIONS.md`). No idea has been tested yet; nothing runs daily.
- The old strategies' paper positions were closed by the user (their report, 2026-12-08).
- EDGAR data loader built (`edgar.py`, #45); covers about 80% of liquid stocks from 2009 (gaps: delisted companies, foreign filers, reorganized companies' old CIKs). Surprise for idea 1 is measured by price reaction.
- Next: idea 1's research script (V1 is written down in `DECISIONS.md`).
- Repo: github.com/karimitaniii/claude-trader (public on purpose, `main`: commit nothing sensitive).

## Setup on the user's Mac

- Repo at `~/Desktop/Claude-Trader`, `.venv` (Python 3.11.9). Other agents work only in their own `~/Desktop/*-Trader`
  folders.
- Two Alpaca paper accounts; keys and account numbers in `~/.alpaca_paper_env` (outside the repo, chmod 600; never
  read or print it).
- Cloud sessions cannot see the Mac. The user runs anything that places orders. Give macOS zsh commands, each in its
  own code block. The agent guard hook allows `source ~/.alpaca_paper_env && ...` but blocks it inside `zsh -c '...'`.

## Working conventions

- Develop on a branch, open a draft PR, merge only when the user says so. Review means re-reading the diff critically,
  running the tests and fixing real findings.
- The cloud environment `claude-trader` allows only Yahoo Finance hosts; GitHub only through `gh api` REST calls.
- Before a new experiment follow the checklist in `DECISIONS.md` and add it to the variants ledger.

## Wanted later

The user's wish list is `I_DONT_LIKE.md`. Wishes only: none authorizes a change to trading behavior.

## Style

- Python, type hints, small pure functions.
- Add tests for anything touching signals, weights or risk limits; new signal/position paths also get a shock test in
  `tests/test_lookahead.py`.
- Explain trade-offs briefly; flag assumptions rather than silently choosing.
