# Open audit findings, 2026-11-30

The findings of four audit files (`AUDIT.md`, `AUDIT-CC.md`, `AUDIT-CODEX.md`, `AUDIT-VSCODE.md`, all written
against `9e82388`). Those files were removed after this list replaced them; read them with
`git show 5363fba:AUDIT.md`. Numbers `A1`-`A39` are `AUDIT.md`'s; `CC`, `CX` and `VS` mark points the reviews added.
First checked 2026-11-27 against `617ad82`; rechecked 2026-11-30 against `5363fba`. Line numbers are `5363fba`'s,
except `data.py` and `risk.py` from #26, which moved lines in both. Items 39-43 were added 2026-12-01 against
`66d972f` (#26) and name functions instead of lines.
Items 2 and 10 name functions too (changed 2026-12-03), and item 3's line numbers are as of #35.
Item numbers are kept when an item closes. Items 44-47 come from the 2026-12-01 reviews of the items 4-7 fixes.

## How it was checked

2026-12-01, with #28 merged into the submit-safety changes and after the review of #29 (item 46 and five untested lock
behaviours): 403 tests pass, and 409 with #30 merged in and two tests added by a re-review of the date check.
With order resends removed and two more lock tests from the comments on #29: 411 tests pass.

2026-12-01, on `6a63813` plus the submit-safety changes (items 4-7): 365 tests pass. The new tests for the fixed
behaviour failed before the change. Fake brokers, and the installed Alpaca SDK with every HTTP request faked: no Alpaca
call, `--submit`, reset or key access. How Alpaca itself behaves is still untested.

2026-12-01, on `6a63813` plus the live-wiring tests (item 20): 355 tests pass. Nineteen deliberate bugs were put into a
scratch copy, one at a time. All ten on the live runners and their risk limits were caught; nine survived (item 20).
A changed kill-switch threshold, then a changed trend average, a trend order sized on an old price and a tighter
hardware cap also survived at first (the last three found by review); tests now catch all four. The reviews posted on
#28 found more survivors: a wrong momentum skip, a momentum trend average other than 200 days, another universe or a
cached download in a runner, momentum `--offline` writing real logs and a trend order sized on the average. After more
tests, a run of 20 live-path bugs (these among them) caught all 20. One more change on the live path passes by
design: automatic kill re-arm does nothing, because the runners never pass it the trend signal. Fake brokers and
downloads only: no Alpaca call, `--submit`, reset or key access; research scripts and backtests not rerun.

2026-12-01, on `66d972f`: 330 tests pass. Eight deliberate bugs in the shadow start and start equity were put into a
scratch copy: five caught, three survived (item 20). Items 39-43 come from the reviews of #26 and the current code.

2026-11-30, on a scratch copy of `5363fba`:

- 278 tests pass.
- Reproduced again with fake brokers: items 3, 4, 5, 8, 9 and 21. Other open
  items were confirmed by reading the code. Item 1 is closed on the code and passing tests, not a new reproduction.
- Ten of item 20's deliberate bugs were put in again, one at a time: all ten survived.
- No Alpaca call, `--submit`, reset or key access; research scripts and backtests not rerun.

2026-11-27 (the **Check** column, except as above):

- **R**: reproduced on 2026-11-27 on a scratch copy of `617ad82`, with fake brokers or fake downloads.
- **C**: confirmed by reading the current code or documents only.
- 191 tests passed on that copy. 37 deliberate bugs were put in one at a time: 20 caught, 17 survived (A5).
- No Alpaca call, `--submit`, reset or key access. Research scripts and backtests were **not** rerun, so no published
  number is re-verified here. Checksums of `data_cache/`, `state/` and `logs/` were unchanged.

Severity: **High** = wrong or missing orders, or a safety rule defeated, in a likely case. **Medium** = the same in a
less likely case, or wrong numbers. **Low** = small or unlikely. No open item rates High.

**12-01** column: **Yes** = can affect the first submit; **After** = affects the days or weekly review after it;
**No** = neither.

## Fix first: can affect the 12-01 submit

| # | Finding (source) | Where now | Check | Sev | 12-01 |
|---|---|---|---|---|---|
| 2 | `--submit` downloads and plans again, then sends with no confirmation, so it can differ from the reviewed dry run (CC missed 2, CX). Printing and the runbook warning exist; nothing binds the two plans | `live.py` `_run_once`, `submit_all`; `trend_live.py` `_run_once`; `RUNBOOK.md` "Daily steps" step 5 | C | Medium | Yes |
| 3 | A month counts as rebalanced when orders are accepted (since item 48's fix: and every sell has filled); later rejected or expired orders are not retried (A2). Manual recovery is documented. Decided 2026-12-01: no automatic retry | `live.py:572-573`, `RUNBOOK.md:314-316` | R: 3 rejected, nothing re-sent, month stays recorded | Medium | Yes |
| 8 | An empty broker calendar passes the freshness check, and a month-end row missing from both the stock and QQQ downloads silently moves the signal day earlier (A31, CX). A day missing from only one download now aborts (#21) | `live.py:183-189, 192-203, 317, 322-330`, `broker.py:90` | R: with 10-30 missing from both, signal day became 10-29, no alert | Low | Yes |
| 10 | Momentum sizes on the previous close at up to 100% gross, no cash buffer (VS). Already listed as a known item | `live.py` `plan_orders`, `_run_once` | C | Low | Yes, if exposure is near 100% |

Manual checks for 12-01 that need no code (CC, CX): dry run on 12-01 and review the picks (a dry run dated 11-30 or
earlier still uses the 10-30 signal, so it cannot preview them); compare the submit run's `planned_order` and `alert`
lines with that dry run (item 2); after any failure stop and follow `RUNBOOK.md` "Failed or unfilled orders" (item 3);
keep `state/` (item 9); run again on 12-02 to log fills. A checkout without the item 4-7 fixes relies on that section
for those too.

## Next: right after the first fills

| # | Finding (source) | Where now | Check | Sev | 12-01 |
|---|---|---|---|---|---|
| 11 | Fills are logged only by a later run looking back 7 days (A26). `compare.py` now says so and lists submitted orders with no logged outcome; the lookback is unchanged | `live.py:148` | C | Low | After |
| 12 | `done_for_day` is treated as final, so a later `filled` is never logged (A30) | `live.py:147` | R with a fake; whether Alpaca does this is unverified | Low | After |
| 13 | A partly filled trend entry is never topped up: any QQQ holding counts as invested (A34). Documented in `RUNBOOK.md:227` | `trend_live.py:57-60` | R (a partial closing-auction fill is unverified) | Medium | After |
| 19 | A mid-month first trade makes the shadow use a different trend day from live (A39) | `compare.py` `shadow_equity`, `risk.py:191`, `live.py:342` | C | Low | After (not if the first trade is 12-01) |

## Then: protection and state

| # | Finding (source) | Where now | Check | Sev | 12-01 |
|---|---|---|---|---|---|
| 20 | Tests miss research and report wiring (A5; the live-runner part is fixed). Surviving bugs: backtest costs zero, `call_seq` removed, walk-forward look-ahead and picks-worst, the start equity of both shadows, the report taking its start from the last trade, dead names kept, risk variants ignoring the risk layer. Not tried again: the kill switch updating on every run (harmless under the hard stop) | `backtest.py`, `walkforward.py`, `compare.py`, `universe.py` | R: all nine survived on 12-01 | Medium | No |
| 22 | The high-water mark only sees days the runner ran; no alert after a gap (A25). `RUNBOOK.md:233` now says to run daily | `live.py:271-275`, `trend_live.py:107-110` | C | Medium | No |
| 23 | State is not tied to an account (A28, A12). The account guard stops swapped keys; swapping keys and numbers together, or replacing an account without deleting state, still applies the old peak and kill flag. Documented in `RUNBOOK.md:28-30` | `live.py:101-104`, `trend_live.py:65-68` | C | Low | No |
| 24 | A stray position makes the trend runner return before the kill check (A6, remaining part). `CX`: blindly liquidating a possibly wrong account is not the fix; it does alert | `trend_live.py:101-104` | R | Low | No |
| 25 | Aborted runs exit with status 0 (A17). Status 1 comes only from uncaught errors, the wrong-account refusal, the lock refusals (item 44), a damaged state file and a refused reset | `live.py:268, 296, 301, 316, 320, 325, 330, 335, 337, 341, 349`, `trend_live.py:104, 129, 133, 147` | R | Low | No |
| 26 | Liquidation skips shorts and rounds a fractional holding up (A18) | `live.py:86, 92-96` | R | Low | No |
| 27 | Equity 0 on the first run fires the kill switch (A20). Unfunded account only | `risk.py:121-122` | R | Low | No |
| 28 | Any `side` other than `buy` becomes a sell; a mistyped risk group caps nothing (A27). Current callers are correct | `broker.py:69`, `risk.py:84-89` | R (group), C (side) | Low | No |

| # | Finding (source) | Where now | Check | Sev | 12-01 |
|---|---|---|---|---|---|
| 45 | If the final state save fails after orders went out, the run logs no alert and no `run_end`, the save error replaces any earlier one, and the month record is lost; the day record is already saved, so the risk is a new plan on a later day (found reviewing items 4-7) | the `finally` blocks in `live.py` and `trend_live.py` | C | Low | No |
| 47 | Without the lock, a killed account's run still saves the whole state, so it could overwrite another run's reset or records. It needs one process able to lock while another cannot, at the same time, on a killed account (CodeRabbit on #29). Kept on purpose: the kill must be remembered | `live.py` `may_save` | C | Low | No |

Liquidation retries reuse the same `-kill` order ID within a day (CX), so a same-day retry may be refused. The runbook
says not to re-submit that day ("Failed or unfilled orders"). The code deliberately does not block it (decided
2026-12-01, with item 4): selling out must stay possible.

## Before the January rebalance

| # | Finding (source) | Where now | Check | Sev | 12-01 |
|---|---|---|---|---|---|
| 29 | Index membership goes stale with no warning; `refresh=True` refreshes prices only. Newest change in the CSV is 2026-10-09 (A16; CX: an old last change does not prove it is wrong; the December reconstitution date is unchecked) | `universe.py:24, 80-83, 140-149` | C | Medium | No |
| 49 | A partly filled QQQ entry counts as "invested", so the trend runner sends nothing more for the whole uptrend, not only a month. Predates #31; DAY orders do not remove it. Found in the #31 review (Codex, Gemini) | `trend_live.py` `plan_trend_orders` | C | Medium | No |
| 50 | Reset replay dates by the run's start time and a fixed 15:00-15:45 ET window: early-close days (12:00-12:45), a run that starts before 15:00 and sends after it, and exactly 15:45:00 are misdated. A same-day morning kill-switch sale also hides an afternoon reset. Only matters once a manual reset is logged. Found in the #31 review (Codex, Gemini) | `compare.py` `can_send_orders`, `reset_days` | C | Low | No |

## Compare report limits left after #26

None places an order; each can make the weekly report wrong or incomplete.

| # | Finding (source) | Where now | Check | Sev | 12-01 |
|---|---|---|---|---|---|
| 39 | No exchange calendar: a reset can be dated too early on a holiday or early-close day, a run just after a holiday is left out until the download moves on, and a holiday right after the last downloaded day can show wrong equity | `compare.py` `can_send_orders`, `undated`, `live_equity` | C | Low | After |
| 40 | A `--submit` run that then aborted still dates a reset, so the backtest can re-enter before the account did. The report prints the reset days | `compare.py` `reset_days` | C | Low | After |
| 41 | A runner run after the close may have its equity filed under the day before, and a reset made then takes the previous close as its peak. When Alpaca updates previous-close equity is unverified | `compare.py` `live_equity`, `risk.py` `replay_reset` | C | Low | After |
| 42 | Head to head uses only days both accounts have equity for, so a drawdown on a missing day is not counted (predates #26) | `compare.py` `head_to_head` | C | Medium | After |
| 43 | A damaged log line stops the report without naming it; the backtest does not announce its own kill; it waits a month to re-enter after some resets and warns about fewer data gaps than `live.py` | `compare.py` `read_events`, `shadow_equity` | C | Low | After |

## Research, data and cleanup

| # | Finding (source) | Where now | Check | Sev | 12-01 |
|---|---|---|---|---|---|
| 30 | A failed download overwrites a good price cache, and a successful retry is dropped when the first reply was empty; the T-bill cache has no check either (A9). Live aborts; research reads the damaged file. CX: do not simply reject every shorter file | `data.py:55-67, 92-94` | R: 5 rows to 0 | Medium | No |
| 31 | Costs missing in places, against rule 2: QQQ references (A38, CX) and the earnings "skip" and "half size" results (CC, CX; docstring admits it) | `analysis/common.py:61`, `backtest.py:105`, `walkforward.py:140`, `analysis/earnings.py:8-9, 93-94` | C | Low | No |
| 32 | A partial earnings download is cached for good, empty replies are skipped silently, the T-bill cache is never refreshed and is forward-filled (A33) | `analysis/earnings.py:35-49`, `data.py:89-90`, `backtest.py:47-50` | C | Low | No |
| 33 | "Today's picks" ranks the latest bar with its own trend rule and ignores the kill switch (A21) | `report.py:139-144` | C | Low | No. Do not compare 12-01 orders with it |
| 34 | All-NaN training scores return `None` and fail later (A22) | `walkforward.py:76-81` | R | Low | No |
| 35 | "2026 YTD" labels go stale in 2027 (A23; CC corrected the lines; CX: a named 2022 drawdown year is fine) | `backtest.py:155-156`, `report.py:97`; years also at `backtest.py:25`, `analysis/universe_compare.py:53` | C | Low | No |
| 36 | `completed_bars` uses local time, unlike `data.finished_bars`; both runners duplicate the state helpers; stale universe comment (A24; "redundant" is too strong, cached reads skip `finished_bars`) | `analysis/common.py:26-28`, `live.py:101-141` and `trend_live.py:65-86`, `data.py:11-14` | C | Low | No |
| 37 | Universe coverage counts forward-filled prices, and only start dates are aligned (A37) | `analysis/universe_compare.py:38, 65-70` | C; effect on current cache not rechecked | Low | No |
| 38 | `.claude/settings.json` enables an unpinned third-party plugin marketplace in a public repo (A security; your call). No dependency vulnerability scan has been run | `.claude/settings.json`, `requirements.txt` | C | Low | No |

## Documentation still wrong

All Low, none changes behaviour. Only `RUNBOOK.md` rows are worth reading before 12-01.

| Where now | Says | Reality |
|---|---|---|
| `RUNBOOK.md:120` | `signal` only on rebalance days | the trend runner logs it on normal days |
| `RUNBOOK.md:101-102` | 15:35 is in both runner headers | not in `trend_live.py` |
| `RUNBOOK.md` and `CLAUDE.md` known items | earnings errors skip names silently | exceptions are printed; only empty replies are silent (CX) |
| `trend_live.py:3` | holds 100% QQQ | 98% target (lines 15-16 say so) |
| `risk.py:104` | kill switch has cooldown and trend re-arm | default is a manual-reset hard stop |
| `broker.py:5` | keys `ALPACA_API_KEY/SECRET_KEY` | also the `ALPACA_TREND_*` pair |
| `broker.py:76` | cutoff about 15:50 ET | refuses with under 15 minutes left |
| `data.py:85` | T-bill rate for reporting and scoring only | also the cash return in `analysis/qqq_trend.py` |
| `data.py:11-14` | static list to be replaced | already replaced (item 36) |
| `README.md:46` | excess Sharpe about 0.72 vs QQQ 0.79 | `CLAUDE.md` records 0.70 vs 0.78 (not rerun) |
| `README.md:8-21` | file tree | omits `trend_live.py`, `report.py`, `analysis/`, `RUNBOOK.md`, `DECISIONS.md` |
| `README.md:13` | position and semis caps | also a 35% hardware cap |
| `README.md:33-41` | how to use | no trend runner |
| `CLAUDE.md` Commands | Python 3.10-3.11 | pinned pandas, numpy, vectorbt need 3.11 or later |
| `CLAUDE.md` Commands | writes `walkforward_oos.png` | writes `walkforward_oos_<universe>.png` |

## Fixed since the audits

PR #19 is `d1cb924`, PR #20 is `617ad82`, PR #21 is `bba8ae6`, PR #22 is `d5cec05`, PR #26 is `66d972f`.

| Finding | Fix | Fixed by | Check |
|---|---|---|---|
| Item 9: a missing state file started fresh silently; a damaged one stopped the run with nothing logged | a damaged or unreadable file logs an alert and exits 1, left as it is (no kill check, liquidation, reset or orders); a kill check date with no kill switch counts as damaged. A missing one, or one with no saved kill switch and no check date, alerts and the run goes on, `--submit` included; a run that aborts before the kill check saves no blank file in its place. The kill switch and the two order dates are checked for type, not for sense (a wrong but numeric peak passes, and a too-large one fires the switch and sells everything; a date in the wrong format passes); unknown or misspelled keys are not noticed | PR #33 | tests |
| Item 21: a reset worked when nothing was killed and lowered the peak | `--reset-kill-switch` is refused (exit 1, alert) unless the saved switch has fired | PR #33 | tests |
| Docs: `live.py` header said a reset re-arms at current equity | says previous-close equity | PR #33 | C |
| Item 20 (live part): tests now fail if the live runner drops the sell-off rule or a cap, reads the trend from the wrong day, ignores membership, changes its parameters (skip included), sizes from the raw targets, picks the weakest names, lets semi equipment out of the semis cap, or moves either runner's 25% kill threshold; if either runner uses another average than 200 days, loads cached data or writes real state or logs in an `--offline` run; if the momentum runner loads another universe; or if the trend runner sizes on an old price, an unfinished price or the average | `tests/test_live.py`, `tests/test_trend_live.py`, `tests/test_signals.py`, `tests/test_universe.py`; no production code changed | #28 | tests, R |
| Item 4: after a refused order, any later `--submit` re-sized the portfolio | neither runner sends a second rebalance or trend batch the day one was attempted. A retry on a later day still plans from the current positions, so it can include small resizing orders (kept, documented in the runbook) | branch `fix/submit-safety` | tests |
| Item 5: a killed run recorded nothing about accepted orders | the day is saved before the first order is sent; if it cannot be saved, nothing is sent | branch `fix/submit-safety` | tests |
| Item 6: buys were sent after a failed sell | the other sells are still attempted, no buy is sent. "Failed" means refused or no reply at submit time, not a later rejection | branch `fix/submit-safety` | tests |
| Item 44 (found reviewing this branch): a run that overlapped another saved its older state over the other's records, so a batch could go out twice | one run or reset per state file at a time (a file lock); the second exits with an alert. If the lock file cannot be used, only a kill-switch liquidation runs; nothing else is sent or saved, and a reset is refused | branch `fix/submit-safety` | R before, tests after |
| Item 46 (found reviewing #29): a run that resumed on a later day (a sleeping machine) sent orders recorded under the old day, so a later run that day could send again | no rebalance or trend order goes out once the New York date has changed since the run started; liquidations still go | #29 | tests |
| Item 7: no request timeout, order POSTs resent on 504 | 20 s limit on connecting and on each wait for data, for every request (not a limit on the whole request); order POSTs are never resent (the review of #29 found that a resend after a 429 skipped the date and cutoff checks). A lost reply still reports an order as failed although Alpaca may hold it (no reconciliation; the runbook says to check) | branch `fix/submit-safety` | tests against the installed SDK; unverified against Alpaca |
| Item 48 (found in the #31 review): a sell that Alpaca accepted and that then did not fill did not stop the buys, and buys went out while sells were pending | a momentum rebalance waits about 2 minutes for every sell to show `filled`; otherwise no buy is sent and the month is not recorded. A pending sell is not cancelled and can fill later. A buy can still be rejected for buying power, and unfilled buys are still not retried (item 3). Liquidations and the trend runner are unchanged | branch `fix/buys-wait-for-sell-fills` | tests; unverified against Alpaca |
| Item 14: slippage uses freshly downloaded unadjusted closes; fills without a close are reported | `compare.py` | #26 | tests |
| Item 15: partly filled orders count in slippage and the start date | `compare.py` | #26 | tests |
| Item 16: equity is filed under the session before the run; non-trading-day runs are skipped | `compare.py` | #26 | tests |
| Item 17: trend shadow has the kill switch, both replay resets, no-overlap and no-prior-month cases say why | `compare.py` | #26 | tests |
| Item 18: head to head starts at the close before the first trade | `compare.py` | #26 | tests |
| Item 1, CC missed 1: truncated stock history silently changed the picks | momentum aborts when a then-member has no price on a lookback or skip day; later joiners only alert; a day missing from both downloads is item 8 | #21 | tests, C |
| Docs: `CLAUDE.md` said 76 tests pass | corrected | #22, #23 | C |
| A1 dry run hid the orders | `planned_order` line per order, before anything is sent | #19 | tests |
| A4 early submit trades the old signal (docs) | runbook warns; behaviour is unchanged on purpose | #19 | C |
| A5 adapter, cutoff and many failure paths untested (part) | new `tests/test_broker.py`, runner failure tests; rest is item 20 | #19, #20 | R |
| A6, VS: data failure blocked the kill switch | kill check and liquidation run before downloads (rest: item 24) | #19 | tests, C |
| CX: order-history failure blocked the kill switch | order polling moved after the kill check | #19 | tests, C |
| A8 short QQQ history meant "invest" | both runners abort under 200 rows | #19 | tests, C |
| CX: missing QQQ values could still mean "invest" | not reachable: a one-ticker download drops empty rows, so the length check counts real values (gaps inside the history are not counted separately) | existing `data.py:66` + #19 | R |
| A19 QQQ date not checked | momentum requires the same last bar and the signal day | #19 | tests |
| A10, VS: momentum could run on the wrong account | QQQ guard (#19); account-number check (#20) | #19, #20 | tests |
| A12 half-written state file (part) | atomic save; rest is item 9 | #19 | tests |
| A28 trend equity logged before the stray abort; swapped keys (part) | abort comes first; account check; rest is item 23 | #19, #20 | C |
| A29 kill alert only once | alerts on every run while killed | #19 | tests |
| A36 no early-close times | runbook "Early-close days" | #19 | C |
| CX: cutoff checked once per batch | checked before each order | #19 | tests |
| CC missed 3: recovery needed caveats | runbook "Failed or unfilled orders" | #19 | C |
| CC missed 4: reset keeps the month record | documented at `RUNBOOK.md:248-251` | #19 | C |
| Docs: planned orders shown; early-submit and "wait for next rebalance" wording; quiet-day lines; missing alerts; kill and liquidation wording; traceback location; reset equity in runbook; `live.py` header on rebalance timing | rewritten | #19 (alerts also #20) | C |

## Review points with nothing left to fix

- **CC and CX corrections to `AUDIT.md`'s text**: A5's "no cap ever fires" and "helper compared with itself" are
  overstated, and a trend `main()` guard test existed; "costs applied in every research path" is wrong (item 31);
  risk-loop vs vectorbt gap measured 0.10-0.16%, not 0.13%; 14 CodeRabbit findings claimed but 13 listed (the missing
  one, if any, is unknown); A7 rated Medium here; wrong line numbers in A23 and A37; "81 tests" was 191 on 11-27, 278 on 11-30, 330 after #26, 355 after #28 and 409 with the submit-safety changes and #30 as well.
- **CX on A3, A13, A16, A19, A23, A24, VS on A3**: wording qualifications, folded into the items above.
- **Priority advice** (CX, VS, CC "Must do" changes): promoting A6, A8, A19 and account checks is done (#19, #20);
  the rest is items 2-10 and the manual checks.
- **12-01 exposure forecast** (A, CX): not a defect. Today's logs show QQQ below its 200-day average on the 11-25
  close. If it still is at the 11-30 close, momentum targets at most 50% gross; picks and weights may change. Trend
  plans nothing only if its account is flat and the signal is still off.

## Never tested against Alpaca (all four audits)

Order submission, repeated client order IDs, closing-auction and partial fills, buying-power checks and the real
cutoff.
