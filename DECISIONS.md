# Decisions and results log

Read when running an experiment or revisiting a decision.

## Tried and dropped

12-1 momentum on Nasdaq-100 tech, and a QQQ 200-day trend rule, showed no edge over holding QQQ (about 85 variants,
none above t = 3). Removed 2026-12-08; the code, numbers and audit are in the git tag `old-strategies-final`.

## Decisions

- 2026-12-08: removed both old strategies with their runners, backtests, research scripts and tests. The repo is
  about the event ideas only. The runners' order-safety code (wrong-account check, one batch a day, buys only after
  sells fill) went with them; bring it back from the tag when an idea passes and needs a runner.
- 2026-12-02: orders are DAY market orders sent 60 to 15 minutes before the close, not market-on-close: on 2026-12-01
  Alpaca's paper account filled 1 of 8 closing orders.
- The kill switch is a hard stop with a manual reset, so a human reviews before trading resumes.

## Before running a new experiment (pre-registration checklist)

1. Hypothesis in one sentence, with the economic reason it should work.
2. Parameters and the pass rule written down BEFORE running (the research standard below). Extra values are
   "sensitivity only", never candidates.
3. Costs on, including a run at double the costs.
4. Timing: a signal from day t trades no earlier than t+1. Any new signal or position path needs a shock test in
   `tests/test_lookahead.py` (perturb prices from t-1 on, nothing earlier may move) with a negative control.
5. Same dates as the benchmark; no trimming of the sample after the fact.
6. Report everything tried, failures included, and add a row to the ledger.

## Research standard for new ideas (agreed with the user 2026-12-03)

Applies to every new idea in the CLAUDE.md roadmap (post-earnings drift, insider buying, index changes, short-term
reversal) and to the LLM layer. It adds to the checklist above; where they differ, this section wins. Changing any
value below needs the user's OK and a dated note here, written before the test it affects.

1. **Written before running** (in the ledger row): hypothesis, the economic reason it should work, who is on the
   other side of the trade and why large funds leave it, parameters, and the pass rule below.
2. **Benchmark and alpha.** Daily returns after all costs, minus the 13w T-bill, regressed on QQQ's excess return plus
   the Fama-French five factors and momentum (Ken French data library, free). Alpha is the intercept; t-stats use
   Newey-West standard errors (they allow for returns that are correlated from day to day).
3. **Data split.** Development data: 2009-01-01 to 2022-12-31. Holdout: 2023-01-01 to the latest data, opened once
   per idea, after the development result is final and recorded. No change to an idea after its holdout is opened;
   a changed idea is a new idea with a new ledger row. Agents and the user have seen how markets moved in 2023-2026,
   so the holdout is only "unopened for this idea", not unseen.
4. **Pass bar on development data** (all of them):
   - alpha t >= 3 and alpha >= 3% a year after costs;
   - deflated Sharpe ratio (adjusted for the number of variants tried for this idea) with probability >= 0.95;
   - at least 200 trades;
   - alpha positive in at least 2 of the 3 equal sub-periods;
   - still positive alpha at double the modelled costs.
5. **Pass bar on the holdout:** alpha t >= 2 after costs.
6. **Variant budget:** at most 20 variants per idea, each a row in the ledger. When the budget is spent without a
   pass, the idea is dropped.
7. **Costs** (replace the flat 5 + 5 bps for these ideas):
   - half the bid-ask spread on each trade, estimated from daily highs and lows (Corwin-Schultz), at least 5 bps;
   - market impact growing with the square root of order size over average daily dollar volume;
   - borrow fees on shorts, at least 1% a year;
   - SEC and FINRA fees on sells.
8. **Universe and size.** Price >= $5 and 20-day average daily dollar volume >= $1M on the signal date. Capacity is
   tested at a **$10,000** account: each position at most 1% of the stock's 20-day average daily dollar volume and at
   most 5% of the account.
9. **Survivorship.** Free price data lacks delisted and acquired companies, so a pass on free data is provisional.
   Before real money it must pass again on data that includes them (paid, later) or with the bias measured.
10. **Paper before money.** A strategy that passes paper-trades for at least 3 months and 50 closed trades,
    whichever comes later. Live return per trade must fall inside the backtest's 95% range, and real fill costs must
    be no worse than the model. Real money only when the user explicitly says so (CLAUDE.md rule 5).

**Small and mid cap, for idea 1 (agreed 2026-12-12, before any test).** On the signal date, rank every stock in the
universe by 20-day average daily dollar volume and leave out the 500 highest; the rest must still pass item 8. Dollar
volume stands in for market value, which we have no good history for, so a large company that trades little counts as
small.

## Variants ledger

| Date | Idea | Variant (hypothesis, parameters, pass rule) | Result |
|---|---|---|---|
| 2026-12-12 | 1 (earnings drift) | V1, written out below | **FAIL** (provisional: no delisted companies). Alpha -8.29% a year, t -2.79; deflated Sharpe 0.753; 1457 trades (the only item passed); 0 of 3 sub-periods positive; -14.05% at double costs. CAGR 2.07% vs QQQ 18.05%, worst drop -54.5%. Before the first session was counted (found in review, fixed): alpha -8.21%, t -2.76, QQQ 17.69% |
| 2026-12-12 | 1 | Diagnostic only, not a candidate: V1 with zero costs | Alpha -2.46% a year, t -0.83, CAGR 8.21%: fails before costs too |
| 2026-12-12 | 1 | Comparison only, not a candidate: V1 with `risk.py` limits | Alpha -2.44% a year, t -1.12, 259 trades, worst drop -27.9%; kill switch fired 2011-08-04 and it stayed in cash. A first run sized its trims from the order day's close (found in review, fixed): alpha -2.40% then |

### Idea 1, V1 (written 2026-12-12, before any run)

- **Hypothesis:** after a very strong price reaction to an earnings report, a smaller stock keeps rising for weeks.
- **Why:** investors take the news in slowly.
- **Other side, and why large funds leave it:** holders taking profits early; large funds cannot buy much of a smaller
  stock without pushing its price up.
- **Universe:** the small and mid cap definition above and item 8. One share class per company, the most traded. An
  announcement within 45 days of the same company's previous one is ignored.
- **Reaction:** the stock's return from the close two sessions before the reaction day to the close of the reaction day
  (the first close after SEC accepted the 8-K), minus QQQ's return over the same days.
- **Signal:** the reaction is in the top 10% of universe reactions from the 63 sessions before that day. No buys until
  63 sessions of reactions exist.
- **Trade:** long only. Buy at the next session's close, sell at the close 40 sessions after the buy (or the stock's next
  close if it has none that day). No stop.
- **Size:** 5% of equity at entry, at most 20 positions. When there are more signals than free places, the largest
  reactions go first and the rest are skipped. A signal for a stock already held is ignored.
- **Cash:** earns the 13w T-bill rate.
- **Risk layer:** the pass verdict is on the plain rule; the result with `risk.py`'s default limits is reported next to
  it and is not a candidate.
- **Pass rule:** research standard items 2-5, with costs and capacity from items 7-8.

**V1 details settled before any run (2026-12-12).** V1 and the standard left these open. Agreed with the user:

- Market impact = 1.0 x the stock's 20-day daily volatility x sqrt(order / 20-day average dollar volume).
- Spread: Corwin-Schultz two-day estimates with the overnight adjustment, negatives set to zero, averaged over 20
  sessions; half of it, at least 5 bps. Spread, volatility and dollar volume are as of the session before the order.
- Fees on sells: SEC 0.3 bps (at or above every rate in 2009-2022), FINRA $0.000166 a share.
- The account starts at $10,000. Never borrow: a buy shrinks to the cash left.
- Deflated Sharpe: daily returns over the T-bill, 1 variant tried.
- Positions open at the end of 2022 are valued at the last close and count as trades.
- `risk.py` comparison: the whole book goes through the limits on every order day; the kill switch stays off once it
  has fired.

Chosen by Claude while writing the script, not put to the user:

- "Previous announcement" for the 45-day rule is any earlier earnings 8-K (item 2.02), ignored ones included.
- A company held at the start of the buy day is ignored.
- The 1% of average dollar volume cap (item 8) applies when buying; sales are not capped.
- Data errors, found when a first run crashed before giving any result: a series with any adjusted close at or below
  zero is dropped whole (AVZO, CBIO, DEC, NFE, VATE; this uses later data to reject a series), and a Low at or below
  zero is treated as missing.
- No volatility estimate means no buy (no such signal occurred); a sale uses the last estimate there is.
- Returns, CAGR and the worst drop are measured from the starting cash, so the first session is counted.
