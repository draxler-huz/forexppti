"""
Central place that loads all settings from environment variables (.env file).
Nothing else in the project should call os.getenv() directly - import from here.
"""
import os
from dotenv import load_dotenv

load_dotenv()


def _get(name: str, default=None, required: bool = False):
    value = os.getenv(name, default)
    if required and not value:
        raise RuntimeError(
            f"Missing required setting '{name}'. Copy .env.example to .env and fill it in."
        )
    return value


# --- Telegram ---
TELEGRAM_API_ID = int(_get("TELEGRAM_API_ID", required=True))
TELEGRAM_API_HASH = _get("TELEGRAM_API_HASH", required=True)
TELEGRAM_PHONE = _get("TELEGRAM_PHONE", required=True)
TELEGRAM_CHANNEL = _get("TELEGRAM_CHANNEL", required=True)

# --- MetaTrader 5 / Exness ---
# Leave these three blank to just attach to whatever account is already
# logged into the open MT5 terminal on this PC (the normal case once you've
# logged in manually). Fill them in only if you want the script itself to
# log in (e.g. running headless, no one at the terminal first).
MT5_LOGIN = _get("MT5_LOGIN", "")
MT5_PASSWORD = _get("MT5_PASSWORD", "")
MT5_SERVER = _get("MT5_SERVER", "")
# Only needed if mt5.initialize() can't auto-find the terminal - the full
# path to terminal64.exe, e.g. "C:\\Program Files\\Exness MetaTrader 5\\terminal64.exe"
MT5_TERMINAL_PATH = _get("MT5_TERMINAL_PATH", "")

# The exact, broker-specific symbol name to actually trade, as it appears in
# your MT5 Market Watch (Exness often suffixes it, e.g. "XAUUSDm").
MT5_SYMBOL = _get("MT5_SYMBOL", "XAUUSDm", required=True)

# The plain-text keyword to look for in Telegram messages to recognise a
# signal as being about this instrument. Channels write "XAUUSD", not your
# broker's suffixed symbol name, so this is deliberately separate from
# MT5_SYMBOL above.
SIGNAL_KEYWORD = _get("SIGNAL_KEYWORD", "XAUUSD")

MAGIC_NUMBER = int(_get("MAGIC_NUMBER", "26121201"))
PRICE_DEVIATION_POINTS = int(_get("PRICE_DEVIATION_POINTS", "50"))

# --- Trading / risk settings ---
MIN_RISK_REWARD = float(_get("MIN_RISK_REWARD", "0.8"))
RISK_PERCENT = float(_get("RISK_PERCENT", "1.0"))
MAX_STOP_DISTANCE_POINTS = float(_get("MAX_STOP_DISTANCE_POINTS", "15.0"))
TRAIL_DISTANCE_POINTS = float(_get("TRAIL_DISTANCE_POINTS", "2.0"))
if TRAIL_DISTANCE_POINTS <= 0:
    raise ValueError("TRAIL_DISTANCE_POINTS must be greater than zero.")

# On a small account, the broker's minimum lot can force more risk than
# RISK_PERCENT intends (e.g. the ideal size rounds to 0.003 lots but the
# broker's floor is 0.01). Setting this > 0 allows bumping up to that
# minimum lot ONLY if doing so wouldn't risk more than this many times
# RISK_PERCENT of the balance - e.g. 2.0 with RISK_PERCENT=1.0 permits up to
# 2% actual risk on that one trade, never more, and otherwise the trade is
# still rejected outright. 0 (default) disables this - no exception at all.
MIN_LOT_RISK_MULTIPLE = float(_get("MIN_LOT_RISK_MULTIPLE", "0.0"))

LOG_FILE = _get("LOG_FILE", "bot.log")

# "INFO" (default) keeps bot.log readable - rejections and skips show a
# one-line reason, but not the raw channel text. Set to "DEBUG" temporarily
# when you need to see exactly why a specific message was rejected (e.g. the
# raw text of a message that failed to parse as a signal, or the full
# risk/sizing trace behind a rejected signal) - it's noisier, so switch back
# to "INFO" once you've diagnosed what you needed.
LOG_LEVEL = _get("LOG_LEVEL", "INFO").upper()
STATE_DB_PATH = _get("STATE_DB_PATH", "bot_state.db")

# A signal older than this (from when it was posted to when the bot sees it)
# is skipped rather than traded - guards against acting on a message replayed
# long after the fact (e.g. after a reconnect), where the entry zone is
# almost certainly no longer meaningful.
MAX_SIGNAL_AGE_MINUTES = int(_get("MAX_SIGNAL_AGE_MINUTES", "3"))

# Maximum allowed difference from the exact channel entry for market execution.
# 0.5 points represents half a displayed gold price point in this bot.
ENTRY_TOLERANCE_POINTS = float(_get("ENTRY_TOLERANCE_POINTS", "0.5"))

# Kill switch: while this file exists in the project folder, new signal
# entries are skipped. Existing positions and matched TP/cancellation
# updates continue to be managed. Create the file to pause; delete to resume.
PAUSE_FILE = _get("PAUSE_FILE", "PAUSE")

# Circuit breaker: once today's realized losses (from MT5's own deal history,
# since midnight UTC) reach this % of today's starting balance, no new trades
# are placed until the next UTC day. Does not affect positions already open -
# their own SL/TP still governs them.
MAX_DAILY_LOSS_PERCENT = float(_get("MAX_DAILY_LOSS_PERCENT", "40.0"))

# Optional: a Telegram chat/channel ID (e.g. "-1001234567890") to receive
# trade alerts (TP1 hit, stop moved to breakeven, final target hit) using the
# SAME logged-in Telegram account the bot already uses to read signals - it
# just also needs to be an admin/member of this chat so it's allowed to post
# there. Leave blank to disable alerts entirely (default).
TELEGRAM_ALERT_CHAT = _get("TELEGRAM_ALERT_CHAT", "") or None

# When true, the bot does everything (reads Telegram, parses, sizes the
# trade) but logs the order it WOULD place instead of calling MT5's
# order_send. Use this to safely exercise the full pipeline, including
# while the market is closed, before ever risking an order.
DRY_RUN = _get("DRY_RUN", "true").strip().lower() in ("1", "true", "yes")
