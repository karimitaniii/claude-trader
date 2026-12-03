# claude-trader

Goal (the user, 2026-12-03): an income plan, not a learning project. Find a real, tested edge in US stocks and
trade it. QQQ buy-and-hold is the default: a strategy gets money only if it beats QQQ after realistic costs, out of
sample, under the research standard below. If nothing passes, QQQ is the answer.

Style (agreed with the user, 2026-12-03): automated, rule-based trades that hold for days to weeks, set off by
company events (earnings, insider filings, index changes) or short-term price moves. Fundamentals and financial
statements are inputs to those events. Orders go out through the broker API, one batch a day at most (kill-switch
liquidations excepted); no one types orders into a broker app. Out of scope: intraday and high-frequency trading
(a speed race against firms with servers inside the exchanges) and 5-10-year judgement-based investing (too few
decisions to test, results take years).

A deterministic algorithmic core makes all trading decisions; an LLM (added last) only produces structured features
or veto flags. The first strategy (12-1 momentum on Nasdaq-100 tech, a textbook 1993 factor) showed no edge beyond
extra QQQ exposure (alpha t=0.33, beta 1.43). Its code is kept as the research and execution base; the files below
still describe that strategy.

## Architecture

Data ingestion -> signal engine -> strategy -> risk checks -> order execution -> logging/monitoring

Current files:
- `data.py`      download and cache adjusted daily closes (yfinance -> `data_cache/close_<hash>.csv`, keyed by
                 ticker set; empty columns retried; today's unfinished bar never cached) and the 13w T-bill rate (`data_cache/irx.csv`)
- `universe.py`  point-in-time Nasdaq-100 membership (jmccarrell/n100tickers, pinned commit) filtered to
                 tech-like names via `universe_data/ndx_sector_map.csv`; `load_universe("pit"|"all"|"static")` ("all" = every sector, comparison only)
- `signals.py`   12-1 momentum -> monthly equal-weight top-N target weights (shifted 1 bar), only names
                 eligible on the signal date; `equal_weights` = same-universe no-selection benchmark
- `backtest.py`  vectorbt backtest vs equal-weight universe and QQQ, with fees and slippage,
                 sub-period stats incl. excess Sharpe (vs 13w T-bill), equity plot
- `risk.py`      risk layer, separate from the strategy and able to override it: position cap, group caps
                 (semis 50%, hardware 35%), sell-off rule (QQQ < 200d SMA -> 50% gross), drawdown kill switch with cooldown;
                 `run_with_risk` is a causal daily loop whose orders are re-run through vectorbt
- `broker.py`    Alpaca PAPER-only wrapper (paper=True hard-coded, endpoint checked), day market
                 orders (sent 60 to 15 min before the close) with deterministic client_order_id; `PaperSimBroker` for offline runs/tests
- `live.py`      daily runner: fills -> fresh prices (today's partial bar dropped) -> kill switch ->
                 monthly targets from previous month-end close -> risk layer -> whole-share orders.
                 Dry run by default; `--submit` sends to paper: one rebalance batch a day at most (both runners;
                 liquidations excepted), no buys after a failed sell, a momentum rebalance's buys only after every sell
                 has filled (waits about 2 minutes, else none are sent and the month stays open), nothing after the New
                 York date changes mid-run. One run per strategy at a time (file lock).
                 Logs: `logs/YYYY-MM-DD.jsonl`,
                 state: `state/live_state.json` (`--offline` uses separate files). Exits unless the broker's
                 account number equals `ALPACA_ACCOUNT_NUMBER` (reset included)
- `trend_live.py` second paper strategy for live comparison: hold QQQ while above its 200d average, else cash.
                 Needs its OWN Alpaca paper account (`ALPACA_TREND_API_KEY/SECRET_KEY`,
                 `ALPACA_TREND_ACCOUNT_NUMBER`, same account check); same kill switch;
                 logs in `logs/trend/`, state in `state/trend_state.json`. Dry run by default, `--submit` sends
- `compare.py`   live paper equity vs a shadow backtest of the same config from the first
                 live trade, fill slippage vs close, failed orders and alerts; covers momentum and the QQQ trend
                 runner (`--strategy momentum|trend|both`), plus both live accounts head to head
- `walkforward.py` rolling 3y-train / 1y-test walk-forward with a 48-combo parameter sweep, OOS report
                 (`python walkforward.py pit|static`)
- `report.py`    visual report: $100k growth vs QQQ, drawdowns, annual returns, start-date sensitivity,
                 holdings by group, today's picks -> `report/*.png` (`python report.py`)
- `analysis/`    reproducible research scripts (`python -m analysis.edge_test|vol_scaling|earnings|universe_compare|qqq_trend|distribution|cost_stress|buy_below`);
                 research only, nothing in live trading imports them
- `us_universe.py` research universe beyond the Nasdaq-100: today's US-listed common stocks (Nasdaq Trader symbol
                 directory -> `universe_data/us_listings.csv`), daily OHLCV per symbol (yfinance ->
                 `data_cache/ohlcv/from_<start>/<SYMBOL>.csv.gz`), and the research standard's liquidity floor
                 (`liquid_mask`: price as traded >= $5, 20-day mean dollar volume >= $1M). Research only
- `factors.py`   Ken French daily US factors (FF5 + momentum, decimals, `data_cache/ff5_mom_daily.csv`; French
                 publishes a month or two late, `load_factors(refresh=True)` for newer days) and the research
                 standard's `alpha_regression`: strategy minus 13w T-bill on QQQ excess + FF5 + Mom, Newey-West
                 t-stats (lags by the Newey-West 1994 rule unless given). Research only
- `tests/`       pytest: no look-ahead, weights, excess Sharpe, fold/selection/stitching logic

## Commands

- Setup: fresh venv (Python 3.10-3.11; vectorbt is picky about numpy/numba), `pip install -r requirements.txt`
- Run backtest: `python backtest.py`
- QQQ-trend paper strategy (second paper account): `export ALPACA_TREND_API_KEY=... ALPACA_TREND_SECRET_KEY=...
  ALPACA_TREND_ACCOUNT_NUMBER=...`, then `python trend_live.py` / `--submit`, daily, same time window as `live.py`
- Paper trading: `export ALPACA_API_KEY=... ALPACA_SECRET_KEY=... ALPACA_ACCOUNT_NUMBER=...` (paper keys), then
  `python live.py` (dry run) / `python live.py --submit`, once per trading day, 15:00-15:35 ET.
  After a kill-switch alert: review, then `python live.py --reset-kill-switch`.
- Walk-forward: `python walkforward.py` (writes `walkforward_oos.png`)
- Tests: `python -m pytest`
- Daily paper steps, cutoff, log lines, kill-switch reset, weekly compare: `RUNBOOK.md`
- Parameter plateau heat map: `python -m analysis.param_plateau` (writes `report/param_plateau_pit.png`)
- Refresh data: call `load_prices(..., refresh=True)`; refresh membership: `universe.refresh_membership()`
  (bump `SOURCE_COMMIT` first; any new ticker must be classified in `ndx_sector_map.csv` or loading fails)
- Wider universe: `us_universe.refresh_listings()`, then `us_universe.download_ohlcv(load_listings()["symbol"])`
  (28 minutes for 5,002 symbols on 2026-12-03, 356 MB, 3 with no data; resumable; `refresh=True` re-downloads
  everything). Loading the whole cache with `load_liquidity_inputs` takes about a minute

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
7. Keep changes small and runnable; run the backtest after each change and report results honestly,
   including when a change makes things worse.

## Known limitations (fix before trusting results)

- The wider universe (`us_universe.py`) is today's listings only: companies delisted or acquired since are missing,
  so early years hold only survivors (in a 43-name sample on 2026-12-03, 13 had prices back to 2008 and 16% passed
  the liquidity floor in mid-2009 vs 60% now). Results on it are provisional (research standard item 9).
- Universe is now point-in-time Nasdaq-100 tech-like members, but with free data: yfinance has no prices
  for acquired/delisted names (XLNX, CTXS, ANSS, SPLK, MXIM, ...), so ~10% of tech member-days are
  untradable and excluded. The tech/non-tech sector map is hand-made (not point-in-time GICS).
  The old static 24-name list is kept only as a comparison (`load_universe("static")`).
- Parameters (lookback 252, skip 21, top_n 8, monthly rebalance, 5 bps fees + 5 bps slippage)
  are untuned defaults.
- Tech's long bull run flatters long-only backtests; always inspect 2022, and 2000-2002 / 2008
  if data allows.
- Stocks in this universe are highly correlated; top-N is less diversified than it looks.
- Risk defaults (15% position, 50% semis, 35% hardware, 25% kill switch, 21-day cooldown, 200d trend) are a priori,
  not tuned. The kill switch is a hard stop on drawdown from the all-time high: once fired, the
  strategy stays in cash until a human reviews and calls `KillSwitch.reset()`. It acts at the next
  close, so gaps can push a loss past 25%.
- Earnings gaps: decided to hold through (see Decisions). About 20% of held-name earnings days move >10%.

## Roadmap (in order; direction changed 2026-12-03)

Done: backtest, walk-forward, point-in-time universe, risk layer, Alpaca paper execution with full logging. The
momentum and QQQ-trend paper runners keep running as a test of the execution plumbing, not of edge.

1. Done 2026-12-03: research standard agreed with the user (below; in full in `DECISIONS.md`).
2. **Wider universe and data, free first.** Started 2026-12-03: `us_universe.py` (listings, OHLCV cache, liquidity
   floor); `factors.py` (Ken French factors and the alpha regression). Still to do: EDGAR data with idea 1.
   All US-listed common stocks above a liquidity floor, not only Nasdaq-100 tech. Free sources: SEC EDGAR (filings, Form 4 insider
   trades, XBRL financials, earnings dates), yfinance (prices; no delisted names), Ken French's data library (factor
   returns). Paid data (the user, 2026-12-03): not before a few months from now, up to $50/month, and only once a
   free source is shown to be the binding gap; the main candidate is price history that includes delisted companies
   (survivorship-free). Prices and vendors unchecked.
3. **Cost model by liquidity**, as set in the research standard (spread, impact, borrow, fees; volume cap).
4. **Ideas, one at a time, in this order**, each first as a research script in `analysis/`:
   1. Post-earnings announcement drift in small and mid caps.
   2. Insider buying (Form 4), especially several insiders buying at the same small company.
   3. Index addition and deletion effects.
   4. Short-term reversal in less liquid names.
   Each one passes the research standard before it gets a paper runner, and paper trading before any real money.
   Real money only when the user explicitly says so (non-negotiable rule 5).
5. Later: LLM feature layer (earnings transcripts, 10-K/10-Q, 8-K) under the same standard. Log LLM outputs live to
   avoid training-data look-ahead bias in evaluation.

## Research standard (agreed with the user 2026-12-03)

In full in `DECISIONS.md`, "Research standard for new ideas"; changing a value needs the user's OK. In short: alpha
after costs over QQQ plus the Fama-French five factors and momentum; development data 2009-2022, holdout 2023 on,
opened once per idea; pass on development with alpha t >= 3, >= 3% a year, deflated Sharpe >= 0.95, 200+ trades,
2 of 3 sub-periods and double costs; pass on the holdout with alpha t >= 2; at most 20 variants per idea; costs from
spread, impact, borrow and fees; price >= $5, $1M+ daily dollar volume, capacity tested at $10k; a pass on free data
is provisional until re-tested with delisted companies; paper-trade 3 months and 50 trades before any real money.

## Status (2026-12-03)

Old roadmap steps 1-5 done and paper trading started (now a test of execution, not of edge): both paper runners
are set up on the user's Mac. First paper orders were sent on 2026-12-01 (8 momentum buys as market-on-close
orders): only 1 of 8 filled (STX, 5 of 9 shares), the other 7
expired at the close. On 2026-12-02 all 8 momentum buys, sent as DAY orders, filled in full.
Repo: github.com/karimitaniii/claude-trader (public on purpose, `main`: commit nothing sensitive).
550 tests pass.

- PR #19 (2026-11-27): runner hardening (kill switch runs before data downloads, atomic state saves, closing cutoff
  checked per order, stale or short data aborts).
- PR #20 (2026-11-27): each runner refuses the wrong Alpaca account (`RUNBOOK.md`, "Account numbers"). Without its
  account number a runner does nothing, kill-switch liquidation included. Both dry runs passed the check on
  2026-11-27: momentum 8 buys (85% gross, 10-30 signal), trend none. Order submission had not yet run against Alpaca then (first orders: 2026-12-01).
- PR #21 (2026-11-30): the momentum runner aborts if a name that was a member on a lookback or skip day has no price
  then, or if dates are repeated or differ from QQQ's. Later joiners without history only warn. See `RUNBOOK.md`.
- PR #22: agent guard hook (`.claude/hooks/guard.py`); agent docs and audits updated.
- PR #26 (2026-12-01): `compare.py` fixes (audit items 14-18: slippage, partial fills, equity dates, kill switch and
  manual resets in both backtests, head to head). Runners and `broker.py` unchanged. Not tried on real fills; its
  remaining limits are items 39-43 in `AUDIT-OPEN.md`.
- PR #31 (2026-12-02, merged): orders are now ordinary DAY market orders sent 60 to 15 minutes before
  the close (15:00-15:45 ET), not market-on-close. Kill-switch liquidations may go earlier but not later than 15
  minutes before the close. Fills happen up to an hour before the close, so `compare.py` fill slippage vs close is
  the number to watch. First used on Alpaca paper 2026-12-02 (buys only: no sell or liquidation yet); known gaps
  are listed in the PR.
- 2026-12-02 paper run from `main` (`295c9af`): the user ran `live.py --submit` just after 15:00 ET; all 8 buys had
  filled in full by 15:03 ET: AMD 15, INTC 117, LITE 8, MRVL 47, MU 10, SNDK 54, STX 3 (now 8), WDC 15. Target was
  50% gross (the hardware cap trims hardware names from 50% to 35%, leaving 85% gross; QQQ below its 200d average
  then scales gross down to 50%). December is recorded as rebalanced. Trend planned no orders (QQQ below trend, in
  cash). Both account checks passed. Fill slippage vs that day's close has not been checked yet.
- PR #33 (2026-12-02): kill-switch state, audit items 9 and 21, both runners: `--reset-kill-switch` is refused unless the switch
  has fired; a damaged state file alerts, exits 1 and is left as it is; a missing one, or one with no saved kill switch and no check date, alerts and the
  run goes on, `--submit` included (a check date with no kill switch counts as damaged). See `RUNBOOK.md`. Covered by tests only, not tried against Alpaca.
- PR #35 (2026-12-03, merged): audit item 48. A momentum rebalance sends its sells, then waits up to about 2 minutes:
  buys go out only once all of them show `filled`. Otherwise it alerts, sends no buys, cancels nothing and does not
  record the month. The trend runner and kill-switch liquidations are unchanged. The Mac's checkout was pulled to it on
  2026-12-03. Covered by tests only: no sell has run against Alpaca, and how fast a paper day sell fills is unmeasured.
  See `RUNBOOK.md`, "Failed or unfilled orders".
- 2026-12-03: PRs #36-#40 merged (income-plan goal, trading style, research standard, `us_universe.py`, folder
  path). The folder was rebuilt at `~/Desktop/Claude-Trader` from GitHub after another agent deleted the old one;
  `logs/` and `state/` were restored from a copy (last written 2026-12-02). Full OHLCV cache downloaded: 4,999 of
  5,002 symbols since 2008 (1,246 pass the liquidity floor in mid-2009, 3,003 now). Other agents work only in their
  own `~/Desktop/*-Trader` folders.

Key results (costs on, PIT universe, 2014-02-03..2026-11-25, final closes, recomputed 2026-11-26; numbers and
reasoning in `DECISIONS.md`):
- $100k becomes: momentum no risk layer $1.45M (CAGR 23.2%, MaxDD -57%); momentum + risk re-armed $1.09M
  (CAGR 20.5%, MaxDD -45%); QQQ buy-and-hold $813k (CAGR 17.8%, MaxDD -35%); QQQ 200d trend $493k (CAGR 13.3%,
  MaxDD -26%); momentum with the live hard-stop kill switch CAGR 14.1% (in cash after the 2021 kill until a human
  resets it).
- Excess Sharpe: QQQ 0.78 > momentum + risk re-armed 0.73 > QQQ trend 0.72 > momentum 0.70; equal-weight universe
  0.75. No evidence of edge beyond leveraged QQQ (alpha t=0.33, beta 1.43). Cost stress (5-40 bps slippage), full
  Nasdaq-100 universe, vol scaling and a distribution-day filter do not change that.
- Walk-forward (48 combos, OOS 2017+) shows excess Sharpe 0.87 vs QQQ 0.77 and default 0.63, with MaxDD -50% vs
  -35%; on the static universe it adds nothing (0.82 vs default 0.82). Grid widened after seeing results and no
  significance test: not adopted.
- About 85 variants tried and none reached t > 3 (ledger in `DECISIONS.md`): be skeptical of any new in-sample win.
- Recent: momentum's equity peaked at $3.25M on 2026-06-22 and was 55% below that on 2026-11-25. QQQ is below
  its 200d average (the trend strategy is in cash). The large 11-20..11-24 moves (e.g. NVDA +31.5% on 11-23) match
  Alpaca's daily bars within 0.6 pts.

Paper trading setup (done 2026-11-25):
- Two Alpaca paper accounts, because an account holds one set of positions and one equity (strategies cannot share
  one): momentum via `live.py` (`ALPACA_API_KEY/SECRET_KEY`), QQQ trend via `trend_live.py`
  (`ALPACA_TREND_API_KEY/SECRET_KEY`). The account numbers differ (verified).
- The user's Mac: repo at `~/Desktop/Claude-Trader` (rebuilt there from GitHub on 2026-12-03 after the old
  `~/Desktop/Claude Trader` was deleted; `logs/` and `state/` restored from a copy), `.venv` (Python 3.11.9), keys and
  account numbers in `~/.alpaca_paper_env` (outside the repo, chmod 600; never read or print it). Before each run:
  `source .venv/bin/activate && source ~/.alpaca_paper_env`. Cloud sessions
  cannot see the Mac (no keys, no files, the folder is not offered to cloud sessions): the user runs the runners
  and pastes output with key values removed. Give macOS zsh commands, each in its own code block.

Working conventions (how this project has been run):
- Cloud session develops on the branch it is given, opens a draft PR, and the user says "review and merge". Review
  means re-reading the diff critically, running the tests, and fixing real findings (several found so far, including a
  1-bar look-ahead in the first QQQ trend baseline). Never merge unasked; unsubscribe from the PR after merging.
- The cloud environment `claude-trader` allows only Yahoo Finance hosts (yfinance works; docs.alpaca.markets and
  most other sites are blocked). GitHub only through `gh api` REST calls. Retry on temporary GitHub 503s.
- Before a new experiment follow the checklist at the top of `DECISIONS.md` and add it to the variants ledger.

Next:
- Research (direction changed 2026-12-03, see Roadmap): research standard agreed (in `DECISIONS.md`); Roadmap
  item 2 continues: factor returns and the alpha regression are in `factors.py`; next is EDGAR data with idea 1.
  Data: free only for now; paid (up to $50/month) in a few months at the earliest.
- Each trading day dry run both runners inside 15:00-15:35 ET (22:00-22:35 on the Mac's clock; see `RUNBOOK.md`);
  `--submit` only when a dry run plans orders and the user chooses to (the user runs it). Run
  `python compare.py --strategy both` from 2026-12-03 (the 12-02 fills need that day's close), then weekly.
- Before the January rebalance: `AUDIT-OPEN.md` item 29 (stale index membership: refresh after the December
  reconstitution). Item 48 is fixed (a momentum rebalance's buys wait for its sells to fill; covered by tests only,
  no sell has run against Alpaca yet).
- Agent sessions: the guard hook allows `source ~/.alpaca_paper_env && ...` but blocks it inside `zsh -c '...'`.
- Done (PR #9): `RUNBOOK.md`; parameter plateau check (`analysis/param_plateau.py`). Result: 252/21/8 = 0.70,
  neighbours 0.67-0.74, rule says PLATEAU; lookback matters more than top_n (63 row 0.88-0.96).
- Fixed 2026-11-26: a midday `live.py` run had cached the unfinished 11-25 bar as a close, which distorted the
  figures published that day (momentum 0.68). `load_prices` now never caches today's bar.
- Known small items, not fixed: `live.py` sizes on the previous close with up to 100% gross (a margin account makes
  an entry rejection unlikely); `report.py` "today's picks" ignores the live kill-switch state; `trend_live.py`
  redirects `live.LOG_DIR` while it runs; `analysis/earnings.py` skips names silently on download errors and never
  refreshes its cache; `compare.py`'s shadow checks its price download for fewer kinds of gap than `live.py`.
- Open from the PR #19/#20 reviews: no order reconciliation; an `order_final` event is logged twice if only its alert
  write fails; missing keys, or a `--reset-kill-switch` that fails on a broker or save error, log no alert; a damaged
  state file stops the run with an alert but no liquidation; the QQQ / stray-position guards exit with status 0; broker
  errors outside the account check are logged in full and could contain account details. The rest of `AUDIT-OPEN.md` is
  also open.
- Open from PR #21: the history abort has no override; a day missing from both downloads goes undetected.
- LLM layer: Roadmap item 5, after the first ideas. Idea for then: free SEC EDGAR 8-K / 10-Q feeds as data inputs,
  with LLM outputs logged live to avoid training-data look-ahead.

## Wanted later (user's backlog, 2026-11-26)

Full wording: `I_DONT_LIKE.md` (master list). Wishes only: none is built, and none authorizes a change to trading
behavior. The rules above still apply (an LLM never sizes or orders; follow the `DECISIONS.md` checklist).
- First priority (agreed): the 12-01 paper trades, fixing what could go wrong there (`AUDIT-OPEN.md`) before new features.
- Run without the user's laptop: scheduled in the cloud (Claude Code, AWS, DigitalOcean or other; undecided).
- Replace equal weights: hold more of the stocks expected to rise more (estimate method undecided).
- Add an AI/LLM layer.
- New inputs: company fundamentals and financial statements, earnings, news, social media and forums, macroeconomics.

## Style

- Python, type hints, small pure functions; pandas/numpy conventions already used in the repo.
- Add tests (pytest) for anything touching signals, weights, or risk limits; new signal/position paths also get a
  shock test in `tests/test_lookahead.py`. Before a new experiment follow the checklist at the top of `DECISIONS.md`
  and add it to the variants ledger there.
- Explain trade-offs briefly; flag assumptions rather than silently choosing.
