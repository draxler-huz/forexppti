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
import uuid
import sys
from collections import OrderedDict
from dataclasses import replace
from datetime import datetime, timezone

import config
from mt5_client import Mt5Client, OrderRejected
from notifier import send_alert
from risk_manager import (
    MAX_RISK_PERCENT,
    calculate_trailing_stop,
    evaluate_signal,
    is_price_valid,
    is_signal_fresh,
    stop_is_at_or_better_than,
    volume_matches_trade_stage,
)
from signal_parser import (
    Signal,
    parse_cancellation,
    parse_signal,
    parse_tp_update,
)
import trade_db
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
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(config.LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("main")
log.info("Per-trade risk is hard-capped at %.1f%% of account balance.", MAX_RISK_PERCENT)

mt5_client = Mt5Client()
_trade_lock = asyncio.Lock()
_reported_orphan_tickets = set()
_reported_resumptions = set()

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


async def handle_message(
    message_id: int,
    sent_at: datetime,
    text: str,
    reply_to_message_id: int | None = None,
):
    if parse_cancellation(text):
        if _already_seen(message_id):
            log.info("Message id=%s already processed, skipping (likely a redelivery).", message_id)
            return
        if reply_to_message_id is None:
            log.warning(
                "Cancellation message id=%s has no reply target; ignoring",
                message_id,
            )
            return
        _queue_trade_cancellation(reply_to_message_id, f"reply message {message_id}")
        return

    tp_hit = parse_tp_update(text)
    if tp_hit is not None:
        if _already_seen(message_id):
            log.info("Message id=%s already processed, skipping (likely a redelivery).", message_id)
            return
        if reply_to_message_id is None:
            log.warning(
                "TP update message id=%s has no reply target; ignoring TP %s update",
                message_id,
                tp_hit,
            )
            return
        update = trade_db.request_tp_update(reply_to_message_id, tp_hit)
        if update is None:
            log.warning(
                "TP update message id=%s references unknown or inactive signal %s",
                message_id,
                reply_to_message_id,
            )
        elif update["accepted"]:
            log.warning(
                "Channel reported TP %s for signal %s; queued %s for trade %s",
                tp_hit,
                reply_to_message_id,
                update["stage"],
                update["trade_id"],
            )
        else:
            log.info(
                "Ignoring duplicate/out-of-order TP %s update for trade %s at stage %s",
                tp_hit,
                update["trade_id"],
                update["stage"],
            )
        return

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
        log.info("Message id=%s did not parse as a tradeable signal, ignoring.", message_id)
        # The text itself isn't logged at INFO level (keeps bot.log clean and
        # avoids repeating channel content in every run), but without it a
        # genuine parser gap is undiagnosable after the fact - you'd only
        # ever see "ignoring" with nothing to compare against. Enable DEBUG
        # logging (see README) to see the exact raw text next to a rejection
        # like this one.
        log.debug("Message id=%s raw text that failed to parse:\n%s", message_id, text)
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
        await _process_signal(signal, message_id)


def _queue_trade_cancellation(signal_message_id: int, source: str) -> None:
    cancellation = trade_db.request_trade_cancellation(signal_message_id)
    if cancellation is None:
        log.warning(
            "Cancellation from %s references unknown or inactive signal %s",
            source,
            signal_message_id,
        )
    elif cancellation["accepted"]:
        log.warning(
            "Cancellation from %s queued for trade %s (signal %s)",
            source,
            cancellation["trade_id"],
            signal_message_id,
        )
    else:
        log.info(
            "Cancellation from %s already queued for trade %s",
            source,
            cancellation["trade_id"],
        )


async def handle_deleted_message(message_id: int) -> None:
    _queue_trade_cancellation(message_id, f"deleted signal message {message_id}")


async def _process_signal(signal: Signal, message_id: int) -> None:
    try:
        if not config.DRY_RUN:
            if trade_db.has_active_trade_for_symbol(signal.instrument):
                log.warning(
                    "Skipping %s signal: a persisted trade is active for %s",
                    signal.direction.upper(),
                    signal.instrument,
                )
                return
            if await mt5_client.has_open_positions_async(signal.instrument):
                log.warning(
                    "Skipping %s signal: the bot already has a position open for %s "
                    "(magic=%s). A manual trade on the same symbol does not block this.",
                    signal.direction.upper(),
                    signal.instrument,
                    config.MAGIC_NUMBER,
                )
                return

        balance = await mt5_client.get_balance_async()
        account_id = await mt5_client.get_account_id_async()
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
    if getattr(plan, "minimum_lot_fallback", False):
        log.warning(
            "Minimum-lot fallback: using %.2f lots at %.2f%% account risk "
            "(hard cap %.1f%%).",
            plan.total_volume,
            100 * plan.risk_amount / balance if balance > 0 else 0,
            MAX_RISK_PERCENT,
        )

    if config.DRY_RUN:
        return

    # Ask the broker how much margin this position would actually require,
    # BEFORE attempting to place it or creating any pending trade record.
    # Without this, an undersized account only finds out via a hard
    # "Order rejected: ... No money" failure from order_send() itself, which
    # (a) wastes the signal entirely and (b) used to leave a dangling
    # "PENDING" record that silently blocked new signals on this symbol for
    # up to 5 minutes until the reconciliation loop aged it out.
    try:
        required_margin = await mt5_client.get_required_margin_async(
            plan.instrument, plan.direction, plan.total_volume
        )
        free_margin = await mt5_client.get_free_margin_async()
    except Exception:
        log.exception("Could not check required margin for %s; skipping this signal", plan.instrument)
        return
    if required_margin > free_margin:
        log.warning(
            "⚠️ [REJECTED] %s - needs $%.2f margin but only $%.2f is free. "
            "Lower RISK_PERCENT, reduce leverage expectations, or add funds.",
            plan.instrument,
            required_margin,
            free_margin,
        )
        return

    trade_id = uuid.uuid4().hex[:16]
    comment = f"fx-{trade_id}"
    trade_db.save_pending_trade(trade_id, plan, account_id, message_id)
    try:
        response = await mt5_client.place_market_order_async(
            symbol=plan.instrument,
            direction=plan.direction,
            volume=plan.total_volume,
            stop_loss=plan.stop_loss,
            take_profit=plan.final_take_profit,
            comment=comment,
        )
    except OrderRejected:
        # The broker gave a DEFINITIVE answer: no order, no position. Clear
        # the pending record immediately instead of waiting up to 5 minutes
        # for the reconciliation loop to age it out - the symbol is free for
        # the next signal right away.
        log.exception(
            "Order for %s was definitively rejected by the broker; clearing pending state %s",
            plan.instrument,
            trade_id,
        )
        trade_db.complete_trade(trade_id)
        return
    except Exception:
        log.exception(
            "Order placement outcome is uncertain for %s; keeping pending state "
            "%s for broker reconciliation",
            plan.instrument,
            trade_id,
        )
        return

    log.info("Managed trade opened: %s", response)
    ticket = response.get("position_ticket")
    if ticket is not None:
        actual_plan = replace(plan, entry=float(response.get("price", plan.entry)))
        trade_db.bind_position(trade_id, int(ticket), actual_plan)
        actual_volume = response.get("position_volume")
        if (
            actual_volume is not None
            and abs(float(actual_volume) - plan.total_volume) > constraints.volume_step / 4
        ):
            trade_db.mark_trade_review(trade_id, int(ticket))
            log.critical(
                "Broker filled %.4f lots but the plan requested %.4f; "
                "staged management paused for ticket %s. Broker SL/TP remain active.",
                float(actual_volume),
                plan.total_volume,
                ticket,
            )
            return
        log.info("Persisted active trade %s at broker ticket %s", trade_id, ticket)
    else:
        log.warning(
            "Order %s filled but position ticket is not yet visible; "
            "reconciliation will match broker comment %s",
            trade_id,
            comment,
        )


def _price_reached(direction: str, price: float, target: float) -> bool:
    return price >= target if direction == "buy" else price <= target


async def _manage_persisted_trade(state: dict, position, current_price: float) -> None:
    trade_id = state["trade_id"]
    plan = state["plan"]
    stage = state["stage"]
    position_ticket = int(position.ticket)
    initial_volume = plan.total_volume
    tolerance = 1e-5
    parcels = plan.parcels

    if stage == "FORCE_CLOSE" or (stage == "FORCE_TP1" and len(parcels) < 2):
        await mt5_client.close_partial_position_async(
            position_ticket,
            plan.direction,
            float(position.volume),
        )
        current_position, _ = await mt5_client.position_snapshot_async(position_ticket)
        if current_position is None:
            trade_db.complete_trade(trade_id)
            log.info("Channel TP update closed trade %s", trade_id)
        return

    if len(parcels) < 2:
        return

    if stage == "TP2_DONE":
        new_stop = calculate_trailing_stop(
            plan.direction,
            current_price,
            config.TRAIL_DISTANCE_POINTS,
        )
        current_stop = float(position.sl or 0)
        if stop_is_at_or_better_than(plan.direction, current_stop, new_stop):
            return
        await mt5_client.move_position_stop_async(
            position_ticket,
            plan.direction,
            new_stop,
        )
        log.info(
            "Trailing stop updated for trade %s to %.3f (price %.3f, distance %.3f)",
            trade_id,
            new_stop,
            current_price,
            config.TRAIL_DISTANCE_POINTS,
        )
        return

    after_tp1_volume = initial_volume - parcels[0].volume
    tp1_closed = abs(float(position.volume) - after_tp1_volume) <= tolerance
    at_breakeven = stop_is_at_or_better_than(
        plan.direction, float(position.sl or 0), float(position.price_open)
    )

    if stage in ("OPEN", "FORCE_TP1"):
        force_tp1 = stage == "FORCE_TP1"
        if not tp1_closed and not at_breakeven:
            if not force_tp1 and not _price_reached(
                plan.direction, current_price, parcels[0].take_profit
            ):
                return
            await mt5_client.close_partial_position_async(
                position_ticket,
                plan.direction,
                parcels[0].volume,
            )

        current_position, _ = await mt5_client.position_snapshot_async(position_ticket)
        if current_position is None:
            trade_db.complete_trade(trade_id)
            return
        if not stop_is_at_or_better_than(
            plan.direction,
            float(current_position.sl or 0),
            float(current_position.price_open),
        ):
            await mt5_client.move_position_stop_async(
                position_ticket,
                plan.direction,
                float(current_position.price_open),
            )
        trade_db.update_trade_stage(trade_id, "TP1_DONE")
        log.info("Trade %s reconciled to TP1_DONE", trade_id)
        await _send_alert(
            f"✅ TP1 HIT on {plan.instrument}!\n"
            f"Closed {parcels[0].volume:.2f} lots at {parcels[0].take_profit:.3f}\n"
            f"Stop loss moved to breakeven ({float(current_position.price_open):.3f})\n"
            f"Bot is now managing the runner."
        )
        return

    if (
        stage not in ("TP1_DONE", "FORCE_TP2")
        or plan.trail_trigger is None
        or plan.trail_stop is None
    ):
        return
    force_tp2 = stage == "FORCE_TP2"

    second_tranche = next(
        (parcel for parcel in parcels[1:] if parcel.take_profit == plan.trail_trigger),
        None,
    )
    tp2_closed = False
    if len(parcels) >= 3:
        expected_after_tp2 = after_tp1_volume - parcels[1].volume
        tp2_closed = abs(float(position.volume) - expected_after_tp2) <= tolerance

    stop_already_trailed = stop_is_at_or_better_than(
        plan.direction, float(position.sl or 0), plan.trail_stop
    )
    tp2_reached = _price_reached(plan.direction, current_price, plan.trail_trigger)
    if not tp2_closed and not stop_already_trailed and not (force_tp2 or tp2_reached):
        return

    if second_tranche is not None and not tp2_closed:
        await mt5_client.close_partial_position_async(
            position_ticket,
            plan.direction,
            second_tranche.volume,
        )

    current_position, _ = await mt5_client.position_snapshot_async(position_ticket)
    if current_position is None:
        trade_db.complete_trade(trade_id)
        return
    if not stop_is_at_or_better_than(
        plan.direction, float(current_position.sl or 0), plan.trail_stop
    ):
        await mt5_client.move_position_stop_async(
            position_ticket,
            plan.direction,
            plan.trail_stop,
        )
    trade_db.update_trade_stage(trade_id, "TP2_DONE")
    log.info("Trade %s reconciled to TP2_DONE", trade_id)
    await _send_alert(
        f"🏁 Target hit on {plan.instrument} at {plan.trail_trigger:.3f}. "
        "Dynamic trailing has started for the runner."
    )


async def trade_management_loop() -> None:
    log.info("Trade manager starting broker/database reconciliation.")
    while True:
        try:
            account_id = await mt5_client.get_account_id_async()
            positions = await mt5_client.get_bot_positions_async()
            states = trade_db.load_active_trades()
            broker_by_ticket = {int(position.ticket): position for position in positions}
            tracked_tickets = set()
            constraints_by_symbol = {}

            for state in states:
                if state["account_id"] != account_id:
                    trade_db.mark_trade_review(
                        state["trade_id"],
                        state["position_ticket"],
                    )
                    log.critical(
                        "Trade %s belongs to MT5 account %s, but current account is %s. "
                        "State moved to manual review; no position will be modified.",
                        state["trade_id"],
                        state["account_id"],
                        account_id,
                    )
                    continue
                ticket = state["position_ticket"]
                position = broker_by_ticket.get(int(ticket)) if ticket is not None else None
                if position is None:
                    position = await mt5_client.find_position_for_trade_async(
                        state["trade_id"], state["symbol"]
                    )

                if position is None:
                    if state["status"] == "PENDING":
                        ambiguous_positions = [
                            item for item in positions if item.symbol == state["symbol"]
                        ]
                        if ambiguous_positions:
                            suspected_ticket = (
                                int(ambiguous_positions[0].ticket)
                                if len(ambiguous_positions) == 1
                                else None
                            )
                            trade_db.mark_trade_review(
                                state["trade_id"],
                                suspected_ticket,
                            )
                            log.critical(
                                "Pending trade %s cannot be matched by its broker "
                                "comment, while %d bot position(s) remain open for %s. "
                                "State moved to manual review; no position was modified.",
                                state["trade_id"],
                                len(ambiguous_positions),
                                state["symbol"],
                            )
                            continue
                        updated = datetime.fromisoformat(state["updated_at"])
                        age = datetime.now(timezone.utc) - updated.astimezone(timezone.utc)
                        if age.total_seconds() > 300:
                            log.error(
                                "Pending trade %s has no matching broker position after "
                                "5 minutes; clearing stale intent",
                                state["trade_id"],
                            )
                            trade_db.complete_trade(state["trade_id"])
                        continue
                    ambiguous_positions = [
                        item for item in positions if item.symbol == state["symbol"]
                    ]
                    if ambiguous_positions:
                        trade_db.mark_trade_review(
                            state["trade_id"],
                            state["position_ticket"],
                        )
                        log.critical(
                            "Could not uniquely match persisted trade %s to broker "
                            "ticket %s, but %d bot position(s) remain open for %s. "
                            "State moved to manual review; no position was modified.",
                            state["trade_id"],
                            state["position_ticket"],
                            len(ambiguous_positions),
                            state["symbol"],
                        )
                        continue
                    log.info(
                        "Broker position for trade %s is closed; removing persisted state",
                        state["trade_id"],
                    )
                    trade_db.complete_trade(state["trade_id"])
                    continue

                tracked_tickets.add(int(position.ticket))
                if state["position_ticket"] is None or int(state["position_ticket"]) != int(position.ticket):
                    actual_plan = replace(
                        state["plan"],
                        entry=float(position.price_open),
                    )
                    trade_db.bind_position(
                        state["trade_id"],
                        int(position.ticket),
                        actual_plan,
                    )
                    state["plan"] = actual_plan
                    log.info(
                        "Reconciled trade %s with broker ticket %s at stage %s",
                        state["trade_id"],
                        position.ticket,
                        state["stage"],
                    )
                    if state["stage"] != "CANCELLED":
                        constraints = constraints_by_symbol.get(state["symbol"])
                        if constraints is None:
                            constraints = await mt5_client.get_symbol_constraints_async(
                                state["symbol"]
                            )
                            constraints_by_symbol[state["symbol"]] = constraints
                        if (
                            state["status"] == "PENDING"
                            and abs(float(position.volume) - actual_plan.total_volume)
                            > constraints.volume_step / 4
                        ):
                            trade_db.mark_trade_review(
                                state["trade_id"],
                                int(position.ticket),
                            )
                            log.critical(
                                "Pending order %s has broker volume %.4f, expected %.4f. "
                                "Its execution stage is ambiguous; staged management "
                                "paused and broker SL/TP left active.",
                                state["trade_id"],
                                float(position.volume),
                                actual_plan.total_volume,
                            )
                            continue

                if state["stage"] == "CANCELLED":
                    current_position, _ = await mt5_client.position_snapshot_async(
                        int(position.ticket)
                    )
                    if current_position is None:
                        trade_db.complete_trade(state["trade_id"])
                        continue
                    await mt5_client.close_partial_position_async(
                        int(current_position.ticket),
                        state["plan"].direction,
                        float(current_position.volume),
                    )
                    remaining_position, _ = await mt5_client.position_snapshot_async(
                        int(current_position.ticket)
                    )
                    if remaining_position is None:
                        trade_db.complete_trade(state["trade_id"])
                        log.warning(
                            "Cancelled trade %s closed at broker ticket %s",
                            state["trade_id"],
                            current_position.ticket,
                        )
                    else:
                        log.error(
                            "Cancellation close for trade %s left %.4f lots open; "
                            "will retry during reconciliation",
                            state["trade_id"],
                            float(remaining_position.volume),
                        )
                    continue

                if state["stage"] == "REVIEW":
                    continue

                if state["trade_id"] not in _reported_resumptions:
                    log.info(
                        "Resuming broker trade %s at stage %s (ticket=%s, volume=%.2f)",
                        state["trade_id"],
                        state["stage"],
                        position.ticket,
                        position.volume,
                    )
                    _reported_resumptions.add(state["trade_id"])

                constraints = constraints_by_symbol.get(state["symbol"])
                if constraints is None:
                    constraints = await mt5_client.get_symbol_constraints_async(
                        state["symbol"]
                    )
                    constraints_by_symbol[state["symbol"]] = constraints
                if not volume_matches_trade_stage(
                    state["plan"],
                    float(position.volume),
                    constraints.volume_step,
                ):
                    trade_db.mark_trade_review(
                        state["trade_id"],
                        int(position.ticket),
                    )
                    log.critical(
                        "Broker volume %.4f for trade %s does not match any "
                        "saved tranche stage. Staged management paused; broker "
                        "SL/TP remain active.",
                        float(position.volume),
                        state["trade_id"],
                    )
                    continue

                current_position, price = await mt5_client.position_snapshot_async(
                    int(position.ticket)
                )
                if current_position is not None and price is not None:
                    await _manage_persisted_trade(state, current_position, price)

            for position in positions:
                if int(position.ticket) not in tracked_tickets and int(position.ticket) not in _reported_orphan_tickets:
                    log.critical(
                        "Unmanaged bot position ticket=%s symbol=%s comment=%r. "
                        "Leaving broker SL/TP untouched; manual reconciliation required.",
                        position.ticket,
                        position.symbol,
                        position.comment,
                    )
                    _reported_orphan_tickets.add(int(position.ticket))

        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Trade reconciliation failed; retrying after reconnect delay.")
            await asyncio.sleep(5)
        else:
            await asyncio.sleep(1)


_telegram_client = None  # set in main() once the client is connected


async def _send_alert(message: str) -> None:
    """Relays a trade-management milestone to TELEGRAM_ALERT_CHAT, if configured."""
    if _telegram_client is not None:
        await send_alert(_telegram_client, message)


async def main():
    global _telegram_client
    trade_db.configure_database(config.STATE_DB_PATH)
    trade_db.init_db()
    client = build_client()
    manager_task = asyncio.create_task(trade_management_loop())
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
            await run_listener(client, handle_message, handle_deleted_message)
    finally:
        manager_task.cancel()
        await asyncio.gather(manager_task, return_exceptions=True)
        await mt5_client.shutdown_async()


if __name__ == "__main__":
    asyncio.run(main())
