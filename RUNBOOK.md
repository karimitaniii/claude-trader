# Paper-trading runbook

Two Alpaca **paper** accounts, one per strategy:

- **Momentum** (`live.py`): keys `ALPACA_API_KEY` / `ALPACA_SECRET_KEY`.
- **QQQ 200d trend** (`trend_live.py`): keys `ALPACA_TREND_API_KEY` / `ALPACA_TREND_SECRET_KEY`.

Each account holds its own positions and equity, so the two strategies cannot share one. Both runners are
dry runs unless you pass `--submit`. Nothing here touches live money.

Keys live in `~/.alpaca_paper_env` (outside the repo, `chmod 600`). Never paste key values into chat or commit them.

## Account numbers (one-time setup)

Each runner refuses to run unless the broker's account number is the one you configured for it. In the Alpaca
paper dashboard, open each account, copy its account number, and add two lines to `~/.alpaca_paper_env`:

```text
export ALPACA_ACCOUNT_NUMBER=<number of the momentum account>
export ALPACA_TREND_ACCOUNT_NUMBER=<number of the QQQ trend account>
```

Take each number from the dashboard of the account that strategy should trade, not from whatever the loaded keys
point at. Then run `source ~/.alpaca_paper_env` and both dry runs. **Do this before the first `--submit`:** without
the numbers neither runner does anything, including a kill-switch liquidation. Do not paste the numbers into chat
or commit them. `--offline` needs no number.

The check cannot catch both the keys and the numbers being swapped together. If you replace a paper account (it
gets a new number), update its line and delete that strategy's state file (`state/live_state.json` or
`state/trend_state.json`): the old kill peak and records belong to the old account. The next run alerts
`no state file` once, which is expected then.

## Daily steps (each trading day, before the cutoff)

Run these from the repo. Use one terminal window for the whole sequence.

1. Go to the repo and activate the virtualenv:

```bash
cd ~/Desktop/Claude\ Trader
source .venv/bin/activate
```

2. Load the paper keys into this shell (the file only contains `export` lines):

```bash
source ~/.alpaca_paper_env
```

3. Dry run both strategies. This plans orders and logs them, and submits nothing:

```bash
python live.py
```

```bash
python trend_live.py
```

4. Read the output. Confirm the `planned_order` lines (ticker, side, quantity) are what you expect before
   anything is sent. Check the `signal`, `risk` and `alert` lines (see "Log lines" below).

5. Submit only after checking step 4. `--submit` downloads and plans again, so compare its `planned_order` lines
   (printed before anything is sent, with no confirmation prompt) with the dry run. As soon as it finishes, also
   compare its `alert` lines in the terminal with the dry run's: act on a new one before the cutoff.

   **Momentum trades on any `--submit` in a month that has no recorded rebalance**, not only on the first trading
   day, and always on the previous month-end signal. An early or "just testing" `--submit` places real paper
   orders. For example, any run dated 2026-11-30 (New York) or earlier in November uses the 10-30 signal; the
   11-30 signal is used from 2026-12-01. Momentum also trades on a kill-switch liquidation. The trend strategy
   plans an order whenever what it wants (in or out of QQQ) differs from what it holds. Submit each strategy once
   per day. Once a rebalance or trend order has been attempted, accepted or not, the runner does not send another
   that day (kill-switch liquidations are not limited this way).

   **A momentum rebalance with sells pauses after sending them** (`waiting_for_sells`) until Alpaca shows every one
   `filled`, for about 2 minutes (a lookup already under way can run a little past that), then sends the buys
   (`sells_filled`). Do not stop it. If a sell is not seen to fill, no buy goes out and the month is not recorded (see
   the `sell(s) not filled` alert). The cutoff is checked again before each buy, so do not start a run with sells in
   its last minutes. The 2 minutes is a judgement: how fast Alpaca paper fills a day sell has not been measured, and
   the wait has not run against Alpaca yet.

```bash
python live.py --submit
```

```bash
python trend_live.py --submit
```

6. Check the logs. `live.py` writes to `logs/YYYY-MM-DD.jsonl` (Eastern date), and `trend_live.py` writes to
   `logs/trend/`. Look at the last events of the day:

```bash
tail -n 20 logs/$(TZ=America/New_York date +%F).jsonl
```

```bash
tail -n 20 logs/trend/$(TZ=America/New_York date +%F).jsonl
```

On days with nothing to trade, momentum normally logs `no_rebalance` and the trend runner `no_orders`, besides the
usual `run_start`, `account`, `signal` (trend) and `run_end` lines. That is expected.

## Cutoff (day market orders)

- Orders are ordinary DAY market orders, not market-on-close. On 2026-12-01 Alpaca's paper account filled only 1
  of 8 market-on-close orders (STX, 5 of 9 shares) and expired the other 7 at the close. A day order fills at once,
  so the code only sends it near the close, where the backtest assumes the fill.
- The code refuses to submit **earlier than 60** or **later than 15** minutes before the close (`broker.py`,
  `can_submit_order`). On a normal day that is **15:00 to 15:45 ET**. You will see an alert such as
  `not submitting: 140 min to close: too early, ...` or `only 12 min to close: too late for the order to fill`.
- A kill-switch liquidation may go out earlier (any time the market is open), but not later than 15 minutes before the
  close.
- The project's own target is to submit **between 15:00 and 15:35 ET**, which leaves a 10-minute margin.
- To resend after a failed day (missing fills): the once-a-month and once-a-day guards in
  `state/live_state.json` stop a second batch. Do not edit the state file by hand without agreeing it first.

Recommended order: dry runs at about 15:00-15:20 ET, then `--submit` for both before 15:35 ET.

**Early-close days** (for example the day after Thanksgiving, usually a 13:00 ET close): every time above moves with
the close (a 13:00 ET close gives a 12:00-12:45 ET window). Submit at least 25 minutes before it. The code checks the
broker's real close time before each order.

## Log lines

Each log line is one JSON object with `ts`, `kind`, and fields specific to that kind. The `alert` and `error`
kinds are also printed to the terminal (stderr).

| kind | meaning | what to do |
|---|---|---|
| `run_start` | run began; mode is `dry_run` or `submit` | none |
| `account` | last-close equity, current positions, last price bar, and whether QQQ is above its 200d average | check equity looks right |
| `signal` | targets from the previous month-end close (only on rebalance days) | compare with the backtest picks if unsure |
| `risk` | targets after the risk layer; `fired` lists any caps or sell-off rules that changed them | note any cap that fired |
| `planned_order` | one order in the plan (symbol, quantity, side), printed on dry and submit runs | review |
| `dry_run` | dry run only: the number of planned orders (nothing was sent) | none |
| `no_orders` | the plan is already at target; trend also: an order was already attempted today | if that attempt failed or was interrupted, see "Failed or unfilled orders" |
| `no_rebalance` | this month is already rebalanced | none |
| `pre_submit` | state and log were writable just before sending new orders | none |
| `order_submitted` | an order was accepted by Alpaca (paper) | confirm it later as a `fill` |
| `waiting_for_sells` | momentum: sells sent, waiting for them to fill before any buy (also when there are no buys) | wait, do not stop the run |
| `sells_filled` | momentum: every sell showed `filled`; the buys follow | none |
| `fill` | an order filled; includes fill price and quantity | check fills against the close in `compare.py` |
| `order_final` | an order ended without filling (rejected, canceled, expired) | see "Errors" |
| `killed` | the kill switch is active and the account is flat | see "Kill switch" |
| `manual_reset` | the kill switch was re-armed by a person | record why in the notes |
| `error` | an exception, with `where` naming the step | see "Errors" |
| `alert` | a human needs to look: kill switch, stale data, failed or unfilled order, cutoff missed | see below |
| `run_end` | run finished (logged even after an error; a wrong-account, "another run", damaged state file or refused reset logs only its `alert`) | none |

## Alerts and errors

- **`unusable QQQ history: ...; aborting`**: QQQ came back with fewer than 200 days, or (momentum) does not end on
  the same day as the stock prices, or lacks 200 days up to and including the month-end signal day. No new rebalance or trend order is sent. While killed, a `--submit` run tries the
  liquidation before this check (it can fail or be cut off; a dry run sends nothing). Re-run the dry run later; do not work around it. If this run sent any order, do not `--submit` again
  today (see "Failed or unfilled orders").
- **`no state file <name>: starting fresh. ...`**: normal on a strategy's first run, after you deleted the file for a
  new paper account, and on a first `--offline` run. The run **goes on**, a `--submit` one included. Once it gets as
  far as the kill check it saves a new file (peak at the last close's equity, not killed, no month or day record), and
  the alert stops. Anywhere else, stop and do not `--submit`: check you are in the right folder, put the old file back
  (if it is gone, rebuild it as below, over any new one), and dry run again. With `--reset-kill-switch` nothing is
  saved: you are probably in the wrong folder.
- **`no saved kill switch in <name>: ...`**: the file is there but its `kill` is `null` and it has no
  `last_kill_check`: a hand edit, or a run of older code that stopped early. The run **goes on**, and once it gets as
  far as the kill check starts a new peak at the last close's equity, not killed. Normal only if the account has not
  traded. Otherwise do not `--submit`: put back the peak and any kill as described below. With `--reset-kill-switch`
  the reset is then refused and nothing is saved.
- **`damaged state file <name> (...)`**: the file is there but cannot be read or lacks what the runner needs. The
  runner exits (status 1) and leaves the file alone: no kill-switch check, reset or orders, so a killed account is
  **not** being liquidated. If the type in brackets is `PermissionError` or another `OSError`, fix access and run
  again; do not edit the file. Otherwise:
  1. Check the dashboard now. The strategy **counts as killed** if any of these is true: the file says
     `"killed": true`; its logs show a `KILL SWITCH` alert since the last `manual_reset`; or the account is 25% or more
     below its peak (the file's `peak` if you can still read it, else the highest equity in the dashboard's history
     since the last reset; the logs can miss the peak day). If it counts as killed, sell everything by hand, however
     far equity has recovered.
  2. Keep a copy, then repair the file. It needs `logged_orders` (a list) and `kill`. If it counts as killed, write
     `"kill": {"peak": <that peak>, "killed": true, "days_killed": 0}` and re-arm with `--reset-kill-switch` after
     review. Only otherwise write `"kill": {"peak": <that peak>, "killed": false, "days_killed": 0}`. Check the digits
     of the peak: too large a number sells everything. Do not write `"kill": null`: it forgets the peak and any kill,
     and with a `last_kill_check` still in the file it counts as damaged.
  3. Keep `last_rebalance_month` (momentum, `"YYYY-MM"`) and `last_submit_day` (`"YYYY-MM-DD"`) as they were, in
     quotes (a bare number counts as damaged): without them a second batch can be sent. If you cannot read them and
     orders went out, enter this month and today.

  Do not just delete the file: that forgets the peak, any kill, and the month and day records.
- **`nothing reset: the kill switch has not fired`**: `--reset-kill-switch` was refused (status 1) and nothing
  changed. Check that you meant this strategy and are in the right folder. After a `could not save the kill state`
  alert the kill may not be in the file.
- **`wrong-account guard: ...`**: the runner exits (status 1) before reading state: no kill-switch check, reset or
  orders. The message says why: a number variable is unset, both hold the same number, the loaded keys belong to a
  different account, or the account could not be read (`cannot verify (<error type>)`: check the connection, and check
  the keys, since an `APIError` can mean they were rejected). Fix
  `~/.alpaca_paper_env`, `source` it again and dry run. While this alert shows, a killed account is **not** being
  liquidated: fix it before the cutoff, or sell by hand in the dashboard.
- **`QQQ held in the momentum account; is it the wrong account?`**: momentum never holds QQQ. Nothing is done, not
  even the kill-switch check. Check which keys and account number are loaded and the Alpaca dashboard.
- **`unexpected positions in the trend account: [...]`**: the same guard for the trend runner.
- **`no price data before this month; aborting`**: there is no month-end row to take the signal from. Investigate.
- **`stale data: last bar <date>; aborting`**: the price data is more than 5 days old. No new rebalance or trend
  order is sent. While killed, a `--submit` run tries the liquidation before this check (it can fail or be cut off; a
  dry run sends nothing). Re-run the dry run later, and check that the
  market data source is up. If this run sent any order, do not `--submit` again today (see "Failed or unfilled
  orders").
- **`no price for [...] on <date> or <date>; aborting`**: a current member's price is missing (usually a failed
  download). Nothing is sent. Re-run the dry run. If the same name keeps failing, stop and investigate; do not
  work around the check.
- **`stock and QQQ trading days differ: {...}; aborting`**: either a download repeats the listed dates (`repeated
  in`), or, from the momentum lookback day on, they are in only one of the two downloads (missing from the other, or
  extra in this one). No rebalance orders are sent. Re-run the dry run. If the same dates stay, stop and investigate;
  do not work around the check. It cannot see a day both downloads miss.
- **`incomplete momentum history (date: members then without a price) {...}; aborting`**: a stock has no price on a
  day the momentum score uses, although it was already in the index that day, so the download is incomplete. No
  rebalance orders are sent. Re-run the dry run. If the same name keeps failing, stop and investigate; do not work
  around the check.
- **`incomplete momentum history (date: names without a price) {...}. Not aborting`**: a current member that joined the
  index after the date shown has no price then, so it is left out of the ranking, or (a gap inside its history) scored
  on an older price. A new listing explains a name only if it listed after that date; a name missing on the later date
  but not the earlier one is a gap. A cut-off download looks like a new listing, so check the listing date. If a name
  is unexplained, re-run the dry run, and if it stays, stop and investigate; do not `--submit`.
  **If an unexplained name first appears on `--submit`**, that run downloaded again and has already sent its orders:
  cancel the open `tm-` orders in the Alpaca paper dashboard at once, before the closing cutoff, and check that they
  show as canceled (how late Alpaca accepts a cancel is not tested here). Do not `--submit` again that day. Then
  follow "Failed or unfilled orders". If Alpaca accepted every order, the month is recorded, so a retry is the "ended
  unfilled" case; if any failed or the cutoff stopped the batch, it is the "failed or was cut off" case. If an order
  filled before you could cancel it, the same two cases apply: the retry plans from the current positions, so its
  dry run shows the corrections to review.
- **`last bar <date> but the previous session was <date>; aborting`**: the data source has not delivered the
  previous trading day yet. Wait a few minutes and re-run.
- **`no price for target [...] on <date>`**: a stock the strategy wants to hold has no price on the latest bar,
  possibly because it left the index and stopped trading. Nothing is sent. Re-run the dry run. If it persists, stop
  and investigate; do not work around the check.
- **`no valid signal on <date>`**: the month-end signal could not be computed. No orders are placed. Investigate
  before the next rebalance.
- **`not submitting: ...; N of M orders were attempted`**: the cutoff passed, the market is closed, the cutoff check
  itself failed, or the New York date changed since the run started (the computer slept, for example; this stops
  rebalance and trend orders, not liquidations). Both are checked before each order, so the first N may already be in
  the account. See "Failed or unfilled orders". **If N is 0 and no earlier run today sent an order**, nothing is in the
  account and the day is not used up: fix the cause and run `--submit` again before the cutoff. After a changed date,
  do a new dry run and review it first.
- **`not submitting: a rebalance order was already attempted today`** (momentum): an earlier `--submit` today got as
  far as sending an order and did not complete the rebalance (an order failed, a sell was not seen to fill, the batch
  was cut off, or the run was stopped). Nothing is sent. See "Failed or unfilled orders".
- **`not submitting: an order was already attempted today`** (trend): an earlier `--submit` today sent, or tried to
  send, an order. Nothing is sent. If it was accepted there is nothing to do; otherwise see "Failed or unfilled
  orders".
- **`a sell failed: not sending the N buy order(s)`**: the other sells were still attempted, the buys were not. See
  "Failed or unfilled orders". If the same sell fails again on the next trading day, read its `error` line and settle
  that position in the dashboard first: the buys stay unsent as long as the sell fails.
- **`sell(s) not filled: <ticker> <status> (...); not sending the N buy order(s), ...`** (momentum): Alpaca accepted
  the sells, but the ones listed were not seen to fill: still working after about 2 minutes, ended unfilled
  (`rejected`, `expired`, `canceled`: the wait stops at once), or they could not be looked up (`lookup failed`). No
  buy is sent and the month is not recorded, so a later run plans again. N is 0 when the rebalance was sells only.
  Nothing is cancelled: a sell still working can fill after the run ends, so check the dashboard, then see "Failed or
  unfilled orders". A sell that has ended unfilled stops the wait for all of them, so others listed as `accepted` or
  `not looked up` were given no time and may well fill or have filled. `not looked up` also appears when Alpaca
  answered so slowly that the time ran out before that sell's turn: it says nothing about the order. A failed lookup
  also logs an `error` with `where=order_lookup`, once per order, even when a retry works. If the same sell keeps
  failing, settle that position in the dashboard first.
- **`wait for sells interrupted (<what>): N buy order(s) not sent, ...`** (momentum): the run was stopped (Ctrl-C) or
  hit an error while waiting for sells to fill. Nothing was cancelled. Check the dashboard, then see "Failed or
  unfilled orders".
- **`another run of this strategy is still going`**: the runner exits (status 1) without doing anything, kill-switch
  liquidation included. Wait for the other run to end, or stop it, then run again. Each run saves the whole state file
  when it ends, so two at once would overwrite each other's records.
- **`could not lock the state file: ...`**: the lock file beside the state file (`state/live_state.lock` or
  `state/trend_state.lock`) could not be opened or locked. Only a kill-switch liquidation still runs, without that
  protection, so make sure no other run is going. Then fix the file or folder.
- **`nothing sent or saved: without the lock only a kill-switch liquidation runs`**: follows the alert above when the
  account is not killed, and for `--reset-kill-switch`. The runner exits (status 1). Fix the lock file and run again
  before the cutoff.
- **`could not save the kill state: ...; liquidating anyway`**: the state file could not be written (for example a
  full disk). The liquidation still goes ahead with `--submit`, but the next run may not remember the kill. Fix the
  disk and check the dashboard. Do not `--submit` again that day. If a later dry run shows no `KILL SWITCH` alert
  while positions you expected to be sold remain, sell them by hand in the dashboard.
- **`could not write the log: ...`** (terminal only): the log folder cannot be written. A new rebalance or trend
  order is refused, but a kill-switch liquidation still goes ahead, so copy the terminal output: it may be the only
  record. Fix the disk, check the dashboard, and do not `--submit` again that day if any order was sent. A fill or
  unfilled-order event that could not be written is logged by a later run, within the 7-day lookback.
- **`order failed: <client_order_id>`**: an order was rejected at submit time, or no usable reply came back (a request
  gives up when connecting, or any wait for data, takes 20 seconds; an order is never resent, not after a gateway
  timeout or a rate limit), so Alpaca may have accepted it. The run keeps going for the other orders, except that no
  buy is sent after a failed sell. Read the `error` line next to it, then see "Failed or unfilled orders".
- **`order <id> ended <status>`**: an order was not filled (for example `rejected`). See "Failed or unfilled orders".
- **`run failed`** (with an `error` before it): the run stopped with an exception. The terminal shows the traceback
  (the `error` line holds only the message). If today's log has any `order_submitted` line, or an `error` line with
  `where=submit` (Alpaca may have accepted an order whose reply was lost), even from before the step that failed, see
  "Failed or unfilled orders". Otherwise fix the cause and re-run the dry run before any
  `--submit`.

## Failed or unfilled orders

Applies after any failed, cut-off, interrupted or unfilled order, and whenever a run that sent orders ended in an
alert or error. A run stopped by hand or by a power cut may log no alert: a `pre_submit` or `planned_order` line on a
`--submit` run with no `order_submitted` line for it means "check the dashboard". So does a `waiting_for_sells` line
with no `sells_filled` or `sell(s) not filled` after it. It does not show that no buy went out: the run may have been
stopped during the wait, or only that line failed to be written (`could not write the log` on the terminal).

1. **Do not run `--submit` again that day.** The runners refuse a second rebalance or trend batch once an order was
   attempted. They do not refuse a second liquidation, so there the rule is yours. Order IDs repeat within a day
   (`tm-YYYYMMDD-TICKER-side`, `-kill` for liquidations), and how Alpaca treats a repeated ID has not been tested here.
2. In the Alpaca paper dashboard, check every order and the positions.
3. On the next trading day, once no earlier order is still open, do a dry run. This also logs the earlier fills
   (the runners only look back 7 days).
4. Then, depending on the case. **If that next trading day is in a new month** (for example, November 30 orders
   followed up on December 1), momentum plans the new month's rebalance from the new month-end signal (here
   November 30). The earlier month's record does not block it, so do not edit the state file; review the new signal and
   orders, then `--submit`. The two momentum cases below are for a retry within the same month.
   - **Momentum, a submission failed or was cut off:** the month is not recorded, so the dry run plans again from the
     current positions. It may also contain small resizing orders. Review, then `--submit`.
   - **Momentum, a sell was not seen to fill (`sell(s) not filled`):** the month is not recorded. On a later trading
     day (a second batch the same day is refused), once no earlier order is open, dry run: it plans from the current
     positions, so sells that did fill are not repeated and the missing buys appear. Review, then `--submit`.
   - **Momentum, the sells filled and all orders were accepted but some buys ended unfilled:** the month is recorded and nothing is retried. To retry,
     set `"last_rebalance_month"` to `null` in `state/live_state.json`, dry run, review (the whole portfolio is
     recalculated from the same month-end signal), then `--submit`. Or leave it until next month.
   - **Trend:** if it holds no QQQ and wants to, it plans the buy again by itself, and if it holds QQQ and wants
     out, the sell. A partly filled entry is **not** topped up.
   - **Liquidation:** while killed and still holding positions, `--submit` sends the sells again.

## Kill switch

- The kill switch fires when previous-close equity is **25%** below the highest value any run has seen
  (`risk.py`, `kill_drawdown`), so run daily. It is checked before any price or order-history request.
- While killed, every run, dry or not, alerts `KILL SWITCH active: ...` (unless a wrong-account guard, a damaged
  state file, or another run of that strategy still going, stops it first). Only `--submit` before the cutoff sells (`-kill` orders). Once the account is flat, a run whose data
  downloads succeed also logs `killed`.
- It stays killed until a person reviews and re-arms it. **Do not re-arm without reviewing why it fired.** Review
  the logs, decide, then run the reset for that strategy:

```bash
python live.py --reset-kill-switch
```

```bash
python trend_live.py --reset-kill-switch
```

  The reset sets the new peak at previous-close equity and logs `manual_reset`. It is refused unless the switch has
  fired. Run it only when the account is flat with no open orders, and not on the day of a liquidation: otherwise the next `--submit`
  can send a second sell for shares already being sold. It does not clear the momentum month record: if this month was already rebalanced, momentum stays in cash
  until next month.

## Weekly compare

Once a week, after both strategies have some fills, compare live paper results with the backtest over the same
dates. The check covers equity, fill slippage against the close, failed orders, and alerts. Run it with both
strategies:

```bash
python compare.py --strategy both
```

It downloads fresh prices on every run (QQQ, the index members, and unadjusted closes for the filled symbols) and
stops if the QQQ download is empty, short or stale. A `WARNING: no price for ...` line means the backtest figures may be wrong: run it again. It writes the same
price cache the runners use, so run it after the daily runs, not at the same time. What to expect:

- A fill from today shows no close (NaN slippage) and is left out of the mean; run it again another day.
- The equity table needs a daily run after the first fill day. Until then it says there is no day to compare yet.
- Partly filled orders that ended canceled or expired count in the slippage table and the start date.
- Equity from weekend runs is ignored. So are weekday runs on days the QQQ download has no row for, or ends too early
  to date; these are listed (expected on exchange holidays, otherwise run it again).
- A holiday right after the last downloaded session cannot be told apart, so a run on it may show wrong equity until
  the download reaches a later day. Run the compare again after the next trading day's runner run.
- A runner run after the 16:00 close may report that day's close, which would be filed under the day before. Run the
  runners before the cutoff.
- If the stock download cannot produce the backtest, the report says why, skips that equity table and carries on.
- Head to head needs two days both accounts have equity for.
- Submitted orders with no logged fill or final status are listed and left out.
- Without equity logged before the first trade, only the fills are reported.
- The shadow backtests apply the kill switch and replay logged manual resets. A reset takes effect from the first
  later `--submit` run between 15:00 and 15:45 ET (09:30 and 15:45 ET before 2026-12-02), skipping a day whose sale was already sent when you reset. The
  report prints those days. Holidays, early closes and aborted runs are not detected, so a printed day can be too early or too late.
  The new peak is the backtest's own close before the day you reset, and later closes are checked against it, so a
  reset can be followed by a new kill.
- After a reset in a month with no recorded rebalance, `live.py` buys at once but the momentum backtest waits for the
  next month, so a gap after such a reset is expected.

Read the output together. Early on, there are few fills, so expect little signal from one week. Use the
`--strategy momentum` or `--strategy trend` flags to look at one strategy at a time.

## Tests

Run after any code change, before submitting anything:

```bash
python -m pytest
```

## Known small items (not fixed, from CLAUDE.md)

- `live.py` sizes on the previous close with up to 100% gross exposure.
- `report.py` "today's picks" ignores the live kill-switch state.
- `trend_live.py` redirects `live.LOG_DIR` while it runs.
- `analysis/earnings.py` skips names silently on download errors.
- `compare.py`'s shadow backtest checks its price download for fewer kinds of gap than `live.py` does.
