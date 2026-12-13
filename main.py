"""
Entry point: listens to the configured Telegram channel, parses each message
as a trade signal, checks it against the risk:reward rule, and if it passes,
places a market order (with SL/TP) on MT5 via Exness - demo account by
default (whatever account is logged into the open terminal).

Run with:  python main.py
Stop with: Ctrl+C

Requires: the Exness MT5 terminal open and logged in on this same Windows PC.
"""
import asyncio
import logging
import os
import sys
from collections import OrderedDict
from datetime import datetime

import config
from mt5_client import Mt5Client
from notifier import send_alert
from risk_manager import evaluate_signal, is_price_valid, is_signal_fresh
from signal_parser import Signal, parse_signal
from telegram_listener import build_client, run_listener

# The dashboard log lines below use emoji and box-drawing characters. On
# Windows, the console's default encoding is often cp1252 (not UTF-8), which
# can't represent those characters - without this, every dashboard line
# raises a UnicodeEncodeError inside the logging module itself (visible as
# "--- Logging error ---" spam in the terminal), even though the same line
# still writes correctly to bot.log. reconfigure() (Python 3.7+) switches the
# console to UTF-8, and errors="replace" means even a console that still
# can't display a character just substitutes it with "?" instead of crashing
# the log call.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass  # best-effort only; fall back to default console encoding

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(config.LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("main")

mt5_client = Mt5Client()
_trade_lock = asyncio.Lock()
_management_tasks = {}

# Dedup guard: remembers recently-seen Telegram message IDs so a redelivered
# message (e.g. after a reconnect) can't trigger a second trade on the same
# signal. Bounded size - oldest entries drop off rather than growing forever
# over a long-running session.
_SEEN_IDS_MAX = 2000
_seen_message_ids: "OrderedDict[int, None]" = OrderedDict()


def _already_seen(message_id: int) -> bool:
    if message_id in _seen_message_ids:
        return True
    _seen_message_ids[message_id] = None
    if len(_seen_message_ids) > _SEEN_IDS_MAX:
        _seen_message_ids.popitem(last=False)
    return False

if config.DRY_RUN:
    log.warning("=" * 60)
    log.warning("DRY RUN MODE: parsing and sizing signals, but NOT placing")
    log.warning("any real orders. Set DRY_RUN=false in .env to go live.")
    log.warning("=" * 60)
else:
    log.warning("=" * 60)
    log.warning("LIVE MODE: real orders WILL be placed on account %s", config.MT5_LOGIN or "(currently logged in)")
    log.warning("=" * 60)


async def handle_message(message_id: int, sent_at: datetime, text: str):
    # Kill switch: create a file named PAUSE (or whatever PAUSE_FILE is set
    # to) in the project folder to instantly stop all new trades, without
    # touching the terminal or restarting the bot. Delete it to resume.
    if os.path.exists(config.PAUSE_FILE):
        log.warning("Paused (found '%s') - skipping message id=%s", config.PAUSE_FILE, message_id)
        return

    if _already_seen(message_id):
        log.info("Message id=%s already processed, skipping (likely a redelivery).", message_id)
        return

    fresh, age_seconds = is_signal_fresh(sent_at, config.MAX_SIGNAL_AGE_MINUTES)
    if not fresh:
        log.info(
            "Message id=%s is %.1f minutes old (over the %d-minute limit), skipping as stale.",
            message_id,
            age_seconds / 60,
            config.MAX_SIGNAL_AGE_MINUTES,
        )
        return

    signal = parse_signal(text, config.SIGNAL_KEYWORD, config.MT5_SYMBOL)
    if signal is None:
        log.info("Message did not parse as a tradeable signal, ignoring.")
        return

    log.info(
        "Parsed signal: %s %s entry=%.3f-%.3f sl=%.3f targets=%s",
        signal.direction.upper(),
        signal.instrument,
        signal.entry_low,
        signal.entry_high,
        signal.stop_loss,
        signal.targets,
    )

    async with _trade_lock:
        await _process_signal(signal)


async def _process_signal(signal: Signal) -> None:
    try:
        if not config.DRY_RUN:
            task = _management_tasks.get(signal.instrument)
            if task is not None and not task.done():
                log.warning(
                    "Skipping %s signal: another managed trade is active for %s",
                    signal.direction.upper(),
                    signal.instrument,
                )
                return
            if await mt5_client.has_open_positions_async(signal.instrument):
                log.warning(
                    "Skipping %s signal: an existing position is open for %s",
                    signal.direction.upper(),
                    signal.instrument,
                )
                return

        balance = await mt5_client.get_balance_async()
        constraints = await mt5_client.get_symbol_constraints_async(config.MT5_SYMBOL)
        realized_pnl_today = await mt5_client.get_today_realized_pnl_async()
        tick = await mt5_client.get_tick_async(config.MT5_SYMBOL)
    except Exception:
        log.exception("Could not read MT5 account/symbol info, skipping signal.")
        return

    valid_entry, execution_entry = is_price_valid(
        direction=signal.direction,
        signal_entry=signal.entry,
        tp1=signal.targets[0],
        current_bid=float(tick.bid),
        current_ask=float(tick.ask),
        tolerance=config.ENTRY_TOLERANCE_POINTS,
    )
    if not valid_entry or execution_entry is None:
        log.info(
            "Signal SKIPPED: entry no longer valid. signal_entry=%.3f "
            "bid=%.3f ask=%.3f tp1=%.3f tolerance=%.3f",
            signal.entry,
            tick.bid,
            tick.ask,
            signal.targets[0],
            config.ENTRY_TOLERANCE_POINTS,
        )
        return

    # Circuit breaker: balance already reflects today's realized P&L (MT5's
    # "balance" excludes floating P&L on open positions), so balance minus
    # today's realized P&L approximates what the account started the day
    # with - assuming no deposits/withdrawals happened today.
    day_start_balance = balance - realized_pnl_today
    if day_start_balance > 0 and realized_pnl_today < 0:
        loss_percent = (-realized_pnl_today / day_start_balance) * 100
        if loss_percent >= config.MAX_DAILY_LOSS_PERCENT:
            log.warning(
                "Circuit breaker TRIPPED: today's realized loss is %.1f%% of day-start "
                "balance (limit %.1f%%). Skipping all new trades until the next UTC day. "
                "realized_pnl=$%.2f day_start_balance=$%.2f",
                loss_percent, config.MAX_DAILY_LOSS_PERCENT, realized_pnl_today, day_start_balance,
            )
            return

    log.info(
        "Symbol constraints for %s: contract_size=%s volume_min=%s volume_max=%s volume_step=%s",
        config.MT5_SYMBOL,
        constraints.contract_size,
        constraints.volume_min,
        constraints.volume_max,
        constraints.volume_step,
    )

    trace: list[str] = []
    plan = evaluate_signal(
        signal,
        account_balance=balance,
        min_risk_reward=config.MIN_RISK_REWARD,
        risk_percent=config.RISK_PERCENT,
        constraints=constraints,
        execution_entry=execution_entry,
        max_stop_distance=config.MAX_STOP_DISTANCE_POINTS,
        min_lot_risk_multiple=config.MIN_LOT_RISK_MULTIPLE,
        trace=trace,
    )

    # The trace is the full step-by-step math (risk distance, lot rounding,
    # allocation, R:R) - genuinely useful when a signal gets rejected and you
    # need to see exactly why, so it's kept at DEBUG rather than dropped
    # entirely. It won't show by default; set logging to DEBUG to see it.
    for line in trace:
        log.debug("  trace: %s", line)

    if plan is None:
        log.warning("❌ [REJECTED] %s - failed safety checks, R:R, or lot sizing. balance=$%.2f", signal.instrument, balance)
        return

    # Approximate profit if every tranche hits its target, in dollars - same
    # math as risk_amount, just on the reward side instead of the risk side.
    # "Approximate" because the final tranche's TP is also where the trailing
    # stop will have moved the earlier tranches to by the time price gets
    # there in live management, so this is the simple/static estimate, not a
    # guarantee of what the trade will actually realize.
    tranche_profits = [
        parcel.volume * constraints.contract_size * abs(parcel.take_profit - plan.entry)
        for parcel in plan.parcels
    ]
    total_target_profit = sum(tranche_profits)

    direction_label = "\U0001f7e2 BUY" if plan.direction == "buy" else "\U0001f534 SELL"
    mode_label = "\U0001f9ea DRY RUN" if config.DRY_RUN else "\U0001f534 LIVE TRADE"
    bar = "█" * 55
    rule = "─" * 55

    log.info(bar)
    log.info(" %s | %s %s", mode_label, direction_label, plan.instrument)
    log.info(bar)
    log.info(" \U0001f4e5 Entry: %.3f  |  \U0001f6d1 Stop Loss: %.3f", plan.entry, plan.stop_loss)
    log.info(" ⚖️  R:R:   %.2f  |  \U0001f4b5 Risk: $%.2f", plan.risk_reward, plan.risk_amount)
    log.info(rule)
    log.info(" %-10s | %-5s | %-8s | %s", "TRANCHES", "LOTS", "TARGET", "POTENTIAL PROFIT")
    for i, (parcel, profit) in enumerate(zip(plan.parcels, tranche_profits), start=1):
        log.info(" TP %-7d | %.2f | %.3f | +$%.2f", i, parcel.volume, parcel.take_profit, profit)
    log.info(rule)
    log.info(" \U0001f3c6 Total Potential Profit: +$%.2f", total_target_profit)
    log.info(bar)

    if config.DRY_RUN:
        return

    try:
        response = await mt5_client.place_market_order_async(
            symbol=plan.instrument,
            direction=plan.direction,
            volume=plan.total_volume,
            stop_loss=plan.stop_loss,
            take_profit=plan.final_take_profit,
        )
    except Exception:
        log.exception("Market order placement failed for %s", plan.instrument)
        return

    log.info("Managed trade opened: %s", response)
    task = asyncio.create_task(mt5_client.manage_trade_async(plan, on_event=_send_alert))
    _management_tasks[plan.instrument] = task

    def finish_management(completed_task):
        if _management_tasks.get(plan.instrument) is completed_task:
            _management_tasks.pop(plan.instrument, None)
        if completed_task.cancelled():
            return
        error = completed_task.exception()
        if error is not None:
            log.error(
                "Trade management failed for %s; broker SL/TP remain active",
                plan.instrument,
                exc_info=(type(error), error, error.__traceback__),
            )

    task.add_done_callback(finish_management)


_telegram_client = None  # set in main() once the client is connected


async def _send_alert(message: str) -> None:
    """Relays a trade-management milestone to TELEGRAM_ALERT_CHAT, if configured."""
    if _telegram_client is not None:
        await send_alert(_telegram_client, message)


async def main():
    global _telegram_client
    client = build_client()
    try:
        async with client:
            _telegram_client = client
            if config.TELEGRAM_ALERT_CHAT:
                # Sending to a chat requires Telethon to have that chat's
                # entity (with its access hash) cached locally first. A raw
                # numeric ID can ONLY be resolved this way if the chat shows
                # up in your dialog list (i.e. you've properly joined it, not
                # just previewed it via an invite link) - get_dialogs() below
                # covers that case. If TELEGRAM_ALERT_CHAT is instead a
                # @username or an invite link (https://t.me/+... or
                # https://t.me/joinchat/...), get_entity() can resolve it
                # directly, the same way TELEGRAM_CHANNEL already does - no
                # dialog membership required. Both are tried; if a channel
                # was only ever previewed (never actually joined) AND you
                # used its numeric ID rather than its invite link/@username,
                # neither will find it, and the error will say so below.
                try:
                    await client.get_dialogs()
                    await client.get_entity(config.TELEGRAM_ALERT_CHAT)
                except Exception:
                    log.exception(
                        "Could not resolve TELEGRAM_ALERT_CHAT=%s at startup. If this is a "
                        "numeric ID, try using the chat's @username or invite link instead "
                        "(the same format TELEGRAM_CHANNEL uses) - a numeric ID only "
                        "resolves for chats you're a fully joined member of, not merely "
                        "previewing via an invite link.",
                        config.TELEGRAM_ALERT_CHAT,
                    )
                await _send_alert(
                    "\U0001f9ea Bot connected. You'll get a message here when TP1 is hit "
                    "on an open trade."
                )
            await run_listener(client, handle_message)
    finally:
        for task in list(_management_tasks.values()):
            task.cancel()
        if _management_tasks:
            await asyncio.gather(*_management_tasks.values(), return_exceptions=True)
        mt5_client.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
