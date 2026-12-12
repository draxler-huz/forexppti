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
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

import config
from mt5_client import Mt5Client
from risk_manager import evaluate_signal
from signal_parser import parse_signal
from telegram_listener import build_client, run_listener

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.FileHandler(config.LOG_FILE), logging.StreamHandler()],
)
log = logging.getLogger("main")

mt5_client = Mt5Client()
_breakeven_tasks = set()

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

    age = datetime.now(timezone.utc) - sent_at
    if age > timedelta(minutes=config.MAX_SIGNAL_AGE_MINUTES):
        log.info(
            "Message id=%s is %.1f minutes old (over the %d-minute limit), skipping as stale.",
            message_id, age.total_seconds() / 60, config.MAX_SIGNAL_AGE_MINUTES,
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

    try:
        balance = await mt5_client.get_balance_async()
        constraints = await mt5_client.get_symbol_constraints_async(config.MT5_SYMBOL)
        realized_pnl_today = await mt5_client.get_today_realized_pnl_async()
    except Exception:
        log.exception("Could not read MT5 account/symbol info, skipping signal.")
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

    plan = evaluate_signal(
        signal,
        account_balance=balance,
        min_risk_reward=config.MIN_RISK_REWARD,
        risk_percent=config.RISK_PERCENT,
        num_targets_to_use=config.NUM_TARGETS_TO_USE,
        constraints=constraints,
    )

    if plan is None:
        log.info(
            "Signal REJECTED (R:R below %.2f, malformed levels, or position "
            "too small for the symbol's minimum lot step). balance=%.2f",
            config.MIN_RISK_REWARD,
            balance,
        )
        return

    log.info(
        "Signal ACCEPTED: %s %s total_volume=%.2f lots entry~%.3f sl=%.3f avg_R:R=%.2f "
        "risk=$%.2f parcels=%s",
        plan.direction.upper(),
        plan.instrument,
        plan.total_volume,
        plan.entry,
        plan.stop_loss,
        plan.risk_reward,
        plan.risk_amount,
        [(p.volume, p.take_profit) for p in plan.parcels],
    )

    for i, parcel in enumerate(plan.parcels, start=1):
        if config.DRY_RUN:
            log.info(
                "[DRY RUN] Would place parcel %d/%d: %s %s volume=%.2f sl=%.3f tp=%.3f "
                "(no order actually sent - set DRY_RUN=false in .env to go live)",
                i, len(plan.parcels), plan.direction.upper(), plan.instrument,
                parcel.volume, plan.stop_loss, parcel.take_profit,
            )
            continue
        try:
            response = await mt5_client.place_market_order_async(
                symbol=plan.instrument,
                direction=plan.direction,
                volume=parcel.volume,
                stop_loss=plan.stop_loss,
                take_profit=parcel.take_profit,
            )
            log.info(
                "Parcel %d/%d placed OK (volume=%.2f tp=%.3f): %s",
                i,
                len(plan.parcels),
                parcel.volume,
                parcel.take_profit,
                response,
            )
        except Exception:
            log.exception(
                "Parcel %d/%d order placement FAILED (volume=%.2f tp=%.3f)",
                i, len(plan.parcels), parcel.volume, parcel.take_profit,
            )

    if (
        not config.DRY_RUN
        and config.BREAKEVEN_AT_TP1
        and plan.breakeven_trigger is not None
        and plan.breakeven_price is not None
    ):
        task = asyncio.create_task(
            mt5_client.manage_breakeven_async(
                symbol=plan.instrument,
                direction=plan.direction,
                trigger_price=plan.breakeven_trigger,
                breakeven_price=plan.breakeven_price,
            )
        )
        _breakeven_tasks.add(task)
        task.add_done_callback(_breakeven_tasks.discard)


async def main():
    client = build_client()
    try:
        async with client:
            await run_listener(client, handle_message)
    finally:
        for task in list(_breakeven_tasks):
            task.cancel()
        if _breakeven_tasks:
            await asyncio.gather(*_breakeven_tasks, return_exceptions=True)
        mt5_client.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
