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
2. `signal_parser.py` extracts instrument, direction (buy/sell), entry zone,
   all profit targets, and stop loss from the message text. Built and
   tested against your sample message format (emoji headers, "ENTRY ZONE
   a – b", "TARGET 01" ... "TARGET 05", "STOP LOSS").
3. `risk_manager.py` computes risk:reward against the average reward across
   the nearest `NUM_TARGETS_TO_USE` targets, and — if that clears
   `MIN_RISK_REWARD` — sizes a position in **lots** (not raw units) using
   the symbol's real contract size and volume step, pulled live from MT5,
   then splits it evenly across those targets as partial take-profits.
4. `mt5_client.py` places one market order per parcel directly through the
   **MetaTrader5** Python package, talking to your already-open terminal.
   MT5 calls run on a dedicated background thread (not the main event loop),
   since MT5's API is synchronous and not safe to call from multiple threads
   at once — this keeps the Telegram connection responsive while an order
   is being placed.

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
- `TELEGRAM_CHANNEL` — the channel's @username (or numeric ID if it has none)
- `MT5_SYMBOL` — the exact symbol from step 4 (e.g. `XAUUSDm`)
- `SIGNAL_KEYWORD` — leave as `XAUUSD` unless the channel writes it differently
- Leave `MT5_LOGIN`/`MT5_PASSWORD`/`MT5_SERVER` blank (you're already logged in manually)
- Adjust `RISK_PERCENT`, `MIN_RISK_REWARD`, `NUM_TARGETS_TO_USE` to taste
  (see the note on `RISK_PERCENT` below if you're testing with a small balance)

### 6. Run
```bash
python main.py
```
First run will ask for the Telegram login code sent to your phone (and your
2FA password if you have one set). After that it's saved in
`telegram_session.session` and won't ask again.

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
- **Small balances on a Standard-lot symbol (like gold) often can't size
  at all at normal risk percentages.** Standard gold contracts risk about
  $1 per $1 of price movement per 0.01 lot, so a typical ~$10-20 stop needs
  $10-20 of risk just to place the smallest possible trade. On a $150
  balance that means 1% risk ($1.50) will reject almost every signal - not
  a bug, just real position-sizing math. `RISK_PERCENT` is set deliberately
  high in `.env.example` for exactly this reason while testing on a small
  demo balance; bring it back down once you're on a realistically-funded
  account or a cent account (smaller effective contract size per lot).
- **The channel's "profit targets" are a list, not one number.** Only the
  nearest `NUM_TARGETS_TO_USE` of them are used, split evenly as partial
  take-profits, all sharing one stop loss. R:R gating uses their average
  reward.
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
