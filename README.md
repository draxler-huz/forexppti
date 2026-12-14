# Forex Telegram Signal Bot (XAU/USD via Exness/MT5)

Watches a Telegram channel you follow for trade signals, parses them,
checks the risk:reward ratio, and — if it clears your bar — automatically
places the trade on your Exness MT5 account. **Run this against your demo
account first.** By default it uses the account already logged into MT5;
setting `MT5_LOGIN`, `MT5_PASSWORD`, and `MT5_SERVER` makes the client log
into the configured account instead.

## How it works

```
Telegram channel  -->  signal_parser.py  -->  risk_manager.py  -->  mt5_client.py
  (Telethon)           (text -> Signal)    (R:R + lot sizing)    (places order via MT5)
```

1. `telegram_listener.py` logs into **your own Telegram account** (not a
   bot) and watches the channel for new messages. A bot token can't read a
   channel you don't administer, so this uses Telethon with your personal
   API credentials instead — it only ever reads, never posts. It also
   listens for deletion events reported for that channel. Entity caching is
   disabled for both the bot and setup-check clients to limit future growth
   of the Telethon session database; this does not shrink an existing session
   file.
2. `signal_parser.py` extracts instrument, direction (buy/sell), entry,
   Unicode or ASCII TP labels, and stop loss from the channel message.
   TP-hit updates are parsed separately from new signals.
   A stop loss on the wrong side of entry is rejected. An otherwise valid
   stop more than 25 points from the entry midpoint is treated as a likely
   typo and replaced with a 6-point stop on the correct side; this correction
   is logged, and risk sizing uses the corrected stop. Stops 25 points or
   closer are not rewritten (and the configured maximum stop-distance gate
   still applies).
3. `risk_manager.py` sizes a position from `RISK_PERCENT` and the symbol's
   live contract size, then allocates it across TP1/TP2/TP3. The bot applies
   the `MIN_RISK_REWARD` gate to the tranche-weighted reward, after lot-step
   rounding, and rejects stop distances above
   `MAX_STOP_DISTANCE_POINTS`. For small positions it falls back to TP1 plus a TP3 runner, or
   TP1 only when the broker's minimum lot prevents a split. After TP2 the
   remaining runner is trailed at `TRAIL_DISTANCE_POINTS` behind the live
   price, tightening only. If calculated
   volume is below the broker minimum, it uses the minimum lot only when the
   resulting stop-loss risk is within the hard 5% account-risk cap.
4. `mt5_client.py` places one market order with the original stop and final
   take-profit. While the bot is running, it closes each tranche at its
   target, moves the remaining stop to breakeven at TP1, then trails it to
   TP1 at TP2; the runner exits at TP3.
   MT5 calls run on a dedicated background thread (not the main event loop),
   since MT5's API is synchronous and not safe to call from multiple threads
   at once — this keeps the Telegram connection responsive while an order
   is being placed.
5. TP-hit replies to the original signal are matched through the persisted
   Telegram message ID. TP1 and TP2 reports queue the corresponding partial
   close/stop adjustment without waiting for MT5 price to cross the target.
   TP3-or-later or an "ALL TP HIT" report closes the remaining position.
   Updates that are not replies to a tracked signal, or arrive out of order,
   are ignored.
   The channel may use a different price feed, so an update can cause an
   earlier or worse fill than the MT5 target; verify this behavior on demo.
6. Cancellation replies to the original signal, and deletions of a tracked
   signal, queue a full close of any matching open position. Only messages
   linked to an active tracked signal can cancel a trade; cancellation
   actions also run while the new-entry `PAUSE` switch is set.

## State persistence and update rules

Before sending an MT5 order, the bot stores a pending trade plan and the
original Telegram signal message ID in the SQLite database (`STATE_DB_PATH`,
default `bot_state.db`). After the order is sent, the record is bound to the
broker position ticket. The broker order is tagged with the bot's magic
number and a short trade ID in its comment so the manager can match positions
if the process exits before saving the ticket.

The manager reconciles SQLite state with broker positions at startup and
every second, retrying after MT5 errors. Broker position volume and stop-loss
values are used to recover the completed stage; MT5 remains authoritative.
Dry-run mode does not create persisted trade records. Positions that cannot be
matched or whose volume does not fit the saved plan are reported for manual
review and are not automatically modified. State is tied to the MT5 login
and server; switching accounts also requires manual review. If the process
disconnects, the broker-side initial stop and final TP remain attached, but
the bot must be running to perform partial closes, trailing, and Telegram
update handling.

TP and cancellation messages must be replies to the **original signal
message**, not another update. TP1 and TP2 reports force the matching
management step without waiting for the local MT5 price to reach the target;
TP3-or-later and "ALL TP HIT" close all remaining volume. This trusts the
channel's feed, which may differ from the broker's, and market execution can
therefore occur at a worse price than the reported target. Out-of-order
TP1/TP2 updates are ignored.

Cancellation replies match phrases such as `CANCEL`, `CANCELLED`,
`CANCELED`, `IGNORE THIS`, `SKIP THIS`, `INVALID SETUP`, `CLOSE MANUALLY`,
`CLOSE NOW`, and `ABORT`. A matching cancellation queues a full close;
unrelated messages and cancellations without a reply target do nothing.
Deleting a tracked original signal also queues a close when Telegram
delivers a `MessageDeleted` event to the listener. If a cancellation arrives
while an order is pending, the manager closes the position if it appears;
it closes only a position it can match safely. An unmatched ambiguous
position goes to manual review; a pending record with no matching position
is discarded after five minutes. These actions run even while `PAUSE` is set.

## Configuration reference

| Setting | Default | Behavior |
|---|---:|---|
| `DRY_RUN` | `true` | Parses and sizes signals without sending orders. |
| `RISK_PERCENT` | `1.0` | Requested account risk budget; sizing is always capped at 5%. The example `.env` requests `5.0`. |
| `MIN_RISK_REWARD` | `0.8` | Minimum tranche-weighted reward/risk ratio. |
| `MAX_STOP_DISTANCE_POINTS` | `15.0` | Rejects signals with wider stops. |
| `TRAIL_DISTANCE_POINTS` | `2.0` | Runner stop distance after TP2; stop only tightens, checked once per second. Trailing trigger is fixed at TP2. |
| `MAX_SIGNAL_AGE_MINUTES` | `3` | Rejects stale signal messages. |
| `ENTRY_TOLERANCE_POINTS` | `0.5` | Maximum adverse price movement allowed before entry. |
| `MAX_DAILY_LOSS_PERCENT` | `40.0` | Stops new entries after the daily realized-loss limit. |
| `STATE_DB_PATH` | `bot_state.db` | SQLite file used for trade state. |
| `PAUSE_FILE` | `PAUSE` | Existing file blocks new entries, not open-position management. |
| `LOG_FILE` | `bot.log` | File receiving bot logs (console output is also enabled). |
| `MAGIC_NUMBER` | `26121201` | Stable identifier used to find this bot's MT5 positions - a manual trade you place yourself (magic=0) is a different "ID badge" and is ignored by the bot entirely, so it never blocks a new signal and the bot never tries to manage it. |
| `PRICE_DEVIATION_POINTS` | `50` | Maximum price deviation for market orders. |
| `MT5_SYMBOL` | `XAUUSDm` | Exact broker symbol to trade. |
| `SIGNAL_KEYWORD` | `XAUUSD` | Plain-text instrument label expected in channel signals. |

`TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_PHONE`, and
`TELEGRAM_CHANNEL` are required. `MT5_LOGIN`, `MT5_PASSWORD`, and
`MT5_SERVER` are optional but must be configured together; if left blank, the
bot uses the account already logged into MT5. `MT5_TERMINAL_PATH` is optional
and is only needed when MT5 cannot locate the terminal automatically.

`RISK_PERCENT` is a requested risk target, not permission to exceed the hard
5% cap. If the broker minimum lot would risk more than 5% at the signal's
stop-loss distance, the signal is rejected. Minimum-lot fallback can exceed
the requested target, so test sizing with a demo account and review the
logged effective risk percentage.

Every decision — parsed, accepted, rejected, and why — is written to
`bot.log` as well as the console.

## Safety guardrails

- **Kill switch**: create an empty file named `PAUSE` (configurable via
  `PAUSE_FILE`) in the project folder to instantly stop all new trades.
  Already-open positions continue to be managed, including confirmed
  channel TP updates. Delete the file to resume new entries.
- **Stale-signal gate**: a message older than `MAX_SIGNAL_AGE_MINUTES` (from
  when it was posted to when the bot processes it) is skipped rather than
  traded — guards against acting on a backlog of messages after a
  reconnect, where the entry zone is no longer meaningful.
- **Duplicate protection**: each Telegram message ID is only ever processed
  once per run, so a redelivered message can't trigger a second trade on
  the same signal.
- **Cancellation handling**: explicit cancellation replies and tracked signal
  deletions are matched to the originating Telegram message ID. A matching
  open trade is closed by the manager; unrelated messages are ignored. An
  ambiguous or account-mismatched trade remains under manual review.
- **Daily loss circuit breaker**: once today's realized losses (pulled from
  MT5's own deal history, UTC day boundary) reach `MAX_DAILY_LOSS_PERCENT`
  of what the account started the day with, no new trades are placed until
  the next UTC day. This only stops *new* trades - any position already
  open keeps running on its own SL/TP regardless. The day-start balance is
  approximated as current balance minus today's realized P&L, which holds
  as long as you haven't deposited/withdrawn funds that same day.
- **Margin pre-check**: before ever placing an order, the bot calls MT5's own
  `order_calc_margin` to work out exactly how much margin the planned
  position would require, and compares it against your account's current
  free margin. If the position needs more than is free, the signal is
  rejected with a clear `needs $X margin but only $Y is free` log line -
  *before* any trade record is created and *before* `order_send` is ever
  called. This is what catches a broker-side "No money" rejection ahead of
  time instead of finding out only after an order attempt fails; a risk
  calculation that looks fine on paper (R:R, lot size) can still need more
  margin than the account actually has free, especially on a small balance.
- **Definitive vs. ambiguous order failures**: if the broker gives a clear,
  final answer that an order was not accepted (e.g. insufficient margin,
  invalid stops, market closed), the bot clears its own pending trade record
  immediately so the symbol is free for the next signal right away. If the
  outcome is genuinely unclear instead (a dropped connection, a timeout, no
  response from MT5), the pending record is deliberately left in place so
  the broker-reconciliation loop can resolve it safely a few minutes later,
  rather than risk assuming "no trade" when one may actually have gone
  through.

None of these replace actually watching `bot.log`, especially early on.

### Diagnosing a rejected or unparsed signal

By default (`LOG_LEVEL=INFO`), a message that fails to parse just logs
`Message id=N did not parse as a tradeable signal, ignoring.` - deliberately
without the raw channel text, so `bot.log` doesn't fill up with repeated
message content. That's enough most of the time, but it gives you nothing to
diagnose a genuine parser gap with after the fact.

Set `LOG_LEVEL=DEBUG` in `.env` when you need to see more:

- The exact raw text of any message that failed to parse as a signal.
- The full step-by-step math behind a rejected signal (risk distance, lot
  rounding, tranche allocation, R:R) - the same detail that was used earlier
  in this project to track down a signal being rejected for a reason that
  turned out to be completely different from what it first looked like.

Switch back to `LOG_LEVEL=INFO` once you've found what you needed - DEBUG is
noisy to leave on permanently.

## Telegram trade alerts (optional)

If you don't want to stare at `bot.log` all day, the bot can message you on
Telegram at two moments: when TP1 is hit (and the stop moves to breakeven),
and when the final target is hit and management finishes for that trade. It
reuses the same Telegram account/session the bot already logs in with to
read signals - no second bot or login required.

1. Create a private Telegram channel or group (e.g. "My Bot Alerts").
2. Add the Telegram account the bot logs in as (the one tied to
   `TELEGRAM_PHONE`) as a member/**admin** of that chat, so it's allowed to
   post, and **actually join it with that account** (not just preview it).
3. Set `TELEGRAM_ALERT_CHAT` to that chat's **@username** if it has one, or
   its **invite link** (`https://t.me/+...`) otherwise - the same kind of
   value `TELEGRAM_CHANNEL` above already uses. Avoid a raw numeric ID here:
   it only resolves for chats this account has fully joined (shows up in its
   own dialog list), which an invite link or @username doesn't require.
4. Run `main.py` - if it's configured, you'll immediately get a
   "Bot connected" confirmation message in that chat (a free, repeatable
   test every time the bot starts, so you don't need to add and remove any
   temporary test code).

Leave `TELEGRAM_ALERT_CHAT` blank (the default) to disable this entirely - no
extra messages are sent anywhere.

A failed alert (chat not resolvable, account not a member/admin there, a
brief network hiccup) is logged to `bot.log` with a specific reason and never
interrupts real trade management - your stop loss and take profits are
enforced by the broker either way, whether or not the notification itself
succeeds.

## Requirements

- **Windows**, because the `MetaTrader5` package only works there.
- The **Exness MT5 terminal installed, open, and logged in** on the same
  PC the whole time the bot runs — it connects to the terminal directly,
  not over the internet to Exness.
- Python 3.10+.

## Setup

### 1. Install dependencies
```bash
pip install -r requirements.txt
```

### 2. Get Telegram API credentials
1. Go to https://my.telegram.org -> log in with your phone number.
2. "API development tools" -> create an app (any name/platform is fine).
3. Copy the **api_id** and **api_hash** it gives you.

### 3. Confirm your MT5 terminal is connected
Open the Exness MT5 terminal and log into your **demo** account (you
already did this — green signal icon, balance showing bottom-right).
Leave it open; the bot attaches to it rather than logging in itself.

### 4. Find your exact symbol name
In the terminal's Market Watch panel, find gold and note its exact spelling
— Exness commonly uses `XAUUSDm` rather than plain `XAUUSD`. Case matters.

### 5. Configure
```bash
cp .env.example .env
```
Edit `.env` and fill in:
- `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_PHONE`
- `TELEGRAM_CHANNEL` — the channel's @username, or its numeric ID if it has
  no public username (common for private/invite-only channels, or ones with
  a stylized display name Telethon can't resolve directly). To find the
  numeric ID: `python list_channels.py` (needs to already be logged in -
  run `generate_session.py` or `check_setup.py` first) lists every
  channel/group you're in with the exact value to paste in.
- `MT5_SYMBOL` — the exact symbol from step 4 (e.g. `XAUUSDm`)
- `SIGNAL_KEYWORD` — leave as `XAUUSD` unless the channel writes it differently
- Leave `MT5_LOGIN`/`MT5_PASSWORD`/`MT5_SERVER` blank to use the account
  already logged in, or set all three to log in explicitly.
- Adjust `RISK_PERCENT` and `MIN_RISK_REWARD` to taste
  (see the note on `RISK_PERCENT` below if you're testing with a small balance)

### 6. Run
```bash
python main.py
```
First run will ask for the Telegram login code sent to your phone (and your
2FA password if you have one set). After that it's saved in
`telegram_session.session` and won't ask again.

**Can't receive the SMS/app code?** (e.g. no phone handy, or Telegram's gone
quiet after a few failed attempts) Use the QR login instead - scan it with
Telegram on any phone already logged into the account you want the bot to
use, and it creates the exact same session file, so `main.py` won't prompt
you again:
```bash
pip install qrcode
python generate_session.py
```

Leave it running, with the MT5 terminal also open, and it reacts to every
new message posted in the channel.

## Important things to know before you trust it with money

- **Position sizing now uses your symbol's real contract size**, fetched
  live from MT5 (`symbol_info().trade_contract_size`) rather than an
  assumption — this was wrong for MT5/lot-based brokers in an earlier
  version of this bot and is why the rewrite was necessary for Exness.
- **Lot sizes normally round down** to the symbol's `volume_step`. If a
  calculated size is below `volume_min`, `MIN_LOT_RISK_MULTIPLE` can permit
  a minimum-lot fallback only when it stays within both that configured
  multiple and the hard 5% account-risk cap. The signal is rejected
  otherwise.
- **Small balances on a Standard-lot symbol (like gold) may not support
  the minimum lot within the 5% hard cap.** Standard gold contracts risk about
  $1 per $1 of price movement per 0.01 lot, so a typical ~$10-20 stop needs
  $10-20 of risk just to place the smallest possible trade. On a $150
  balance the minimum lot may exceed the cap, so the bot will reject the
  signal - not a bug, just position-sizing math. Use a demo or cent account
  with suitable contract sizing rather than raising the cap.
- **The channel's "profit targets" are a list, not one number.** The staged
  plan uses TP1, TP2, and TP3, with small-lot fallbacks when the broker's
  minimum volume or step prevents a 50/30/20 split. The R:R gate weights
  rewards by the actual tranche volumes after rounding.
- **Entry price used for R:R math is the midpoint of the entry zone**, not
  the exact fill price you'll get, since this places a market order
  immediately rather than waiting for the zone.
- **A target on the wrong side of entry rejects the whole signal** (e.g. a
  SELL where a used target is above the entry zone) rather than trading it
  anyway.
- **You are responsible for anything this places.** I can't access your
  Telegram or MT5 accounts — you supply your own credentials, run this on
  your own machine, and decide when (if ever) to point it at a real
  account instead of the demo. Paper trade for a meaningful stretch and
  check `bot.log` against what you'd expect first.
- **"Unsupported filling mode" errors**: `mt5_client.py` tries to auto-pick
  a filling mode your symbol supports (IOC, then FOK, then Return), but if
  Exness still rejects it, check `symbol_info().filling_mode` for your
  exact symbol and the error in `bot.log`.
- Telegram's terms restrict automated use of personal accounts for some
  purposes; reading messages from a channel you're a member of with
  Telethon is a common and widely-used pattern, but it's worth knowing
  it's your personal account's session driving this, not an anonymous bot.

## Files

| File | Purpose |
|---|---|
| `config.py` | Loads and validates all settings from `.env` |
| `signal_parser.py` | Parses signals, TP-hit updates, and cancellations |
| `risk_manager.py` | R:R gate + lot sizing -> `TradePlan` |
| `mt5_client.py` | Places orders via the MetaTrader5 package |
| `telegram_listener.py` | Telethon client watching the channel |
| `trade_db.py` | SQLite persistence for active trade plans and stages |
| `main.py` | Wires it all together, logs everything |
