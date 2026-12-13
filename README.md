# Forex Telegram Signal Bot (XAU/USD via Exness/MT5)

Watches a Telegram channel you follow for trade signals, parses them,
checks the risk:reward ratio, and — if it clears your bar — automatically
places the trade on your Exness MT5 account. **Run this against your demo
account first.** Nothing about the code tells it which account to use —
that's entirely decided by which account is logged into your MT5 terminal
when you run it.

## How it works

```
Telegram channel  -->  signal_parser.py  -->  risk_manager.py  -->  mt5_client.py
  (Telethon)           (text -> Signal)    (R:R + lot sizing)    (places order via MT5)
```

1. `telegram_listener.py` logs into **your own Telegram account** (not a
   bot) and watches the channel for new messages. A bot token can't read a
   channel you don't administer, so this uses Telethon with your personal
   API credentials instead — it only ever reads, never posts.
2. `signal_parser.py` extracts instrument, direction (buy/sell), entry,
   Unicode or ASCII TP labels, and stop loss from the channel message.
   TP-hit and completed-result updates are rejected explicitly.
3. `risk_manager.py` sizes a position from `RISK_PERCENT` and the symbol's
   live contract size, then allocates it across TP1/TP2/TP3. The bot applies
   the `MIN_RISK_REWARD` gate to the tranche-weighted reward, after lot-step
   rounding, and rejects stop distances above
   `MAX_STOP_DISTANCE_POINTS`. For small positions it falls back to TP1 plus a TP3 runner, or
   TP1 only when the broker's minimum lot prevents a split.
4. `mt5_client.py` places one market order with the original stop and final
   take-profit. While the bot is running, it closes each tranche at its
   target, moves the remaining stop to breakeven at TP1, then trails it to
   TP1 at TP2; the runner exits at TP3.
   MT5 calls run on a dedicated background thread (not the main event loop),
   since MT5's API is synchronous and not safe to call from multiple threads
   at once — this keeps the Telegram connection responsive while an order
   is being placed.

The bot manages one open position per configured symbol. Keep it running for
partial closes and stop adjustments; the broker-side initial stop and final
TP remain attached to the position if the process disconnects.

Every decision — parsed, accepted, rejected, and why — is written to
`bot.log` as well as the console.

## Safety guardrails

- **Kill switch**: create an empty file named `PAUSE` (configurable via
  `PAUSE_FILE`) in the project folder to instantly stop all new trades —
  checked on every incoming message, so there's no delay or restart needed.
  Delete the file to resume.
- **Stale-signal gate**: a message older than `MAX_SIGNAL_AGE_MINUTES` (from
  when it was posted to when the bot processes it) is skipped rather than
  traded — guards against acting on a backlog of messages after a
  reconnect, where the entry zone is no longer meaningful.
- **Duplicate protection**: each Telegram message ID is only ever processed
  once per run, so a redelivered message can't trigger a second trade on
  the same signal.
- **Daily loss circuit breaker**: once today's realized losses (pulled from
  MT5's own deal history, UTC day boundary) reach `MAX_DAILY_LOSS_PERCENT`
  of what the account started the day with, no new trades are placed until
  the next UTC day. This only stops *new* trades - any position already
  open keeps running on its own SL/TP regardless. The day-start balance is
  approximated as current balance minus today's realized P&L, which holds
  as long as you haven't deposited/withdrawn funds that same day.

None of these replace actually watching `bot.log`, especially early on.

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
- Python 3.9+.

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
- Leave `MT5_LOGIN`/`MT5_PASSWORD`/`MT5_SERVER` blank (you're already logged in manually)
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
- **Lot sizes round down, never up**, to the symbol's `volume_step`. If
  your risk amount is too small to reach even the minimum lot
  (`volume_min`), that parcel — or the whole signal — is correctly
  skipped rather than over-risking.
- **`MIN_LOT_RISK_MULTIPLE` is a bounded, opt-in exception to the rule
  above** — not a way to silently override your risk settings. When a
  signal's ideal size rounds below the broker's minimum lot, this allows
  bumping up to that minimum *only if* the resulting actual risk stays
  within `MIN_LOT_RISK_MULTIPLE × RISK_PERCENT` of your balance (e.g. a
  value of `2.0` with `RISK_PERCENT=1.0` permits up to 2% actual risk on
  that one trade, and no more). If the real risk at the minimum lot would
  exceed that cap, the trade is still rejected outright. Left at the
  default `0.0`, this does nothing — exactly the original behavior.
- **Small balances on a Standard-lot symbol (like gold) often can't size
  at all at normal risk percentages.** Standard gold contracts risk about
  $1 per $1 of price movement per 0.01 lot, so a typical ~$10-20 stop needs
  $10-20 of risk just to place the smallest possible trade. On a $150
  balance that means 1% risk ($1.50) will reject almost every signal - not
  a bug, just real position-sizing math. `RISK_PERCENT` is set deliberately
  high in `.env.example` for exactly this reason while testing on a small
  demo balance; bring it back down once you're on a realistically-funded
  account or a cent account (smaller effective contract size per lot).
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
| `signal_parser.py` | Regex-based parser: message text -> `Signal` |
| `risk_manager.py` | R:R gate + lot sizing -> `TradePlan` |
| `mt5_client.py` | Places orders via the MetaTrader5 package |
| `telegram_listener.py` | Telethon client watching the channel |
| `main.py` | Wires it all together, logs everything |
