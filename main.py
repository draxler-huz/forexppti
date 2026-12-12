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

if config.DRY_RUN:
    log.warning("=" * 60)
    log.warning("DRY RUN MODE: parsing and sizing signals, but NOT placing")
    log.warning("any real orders. Set DRY_RUN=false in .env to go live.")
    log.warning("=" * 60)
else:
    log.warning("=" * 60)
    log.warning("LIVE MODE: real orders WILL be placed on account %s", config.MT5_LOGIN or "(currently logged in)")
    log.warning("=" * 60)


async def handle_message(text: str):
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
        balance = mt5_client.get_balance()
        constraints = mt5_client.get_symbol_constraints(config.MT5_SYMBOL)
    except Exception:
        log.exception("Could not read MT5 account/symbol info, skipping signal.")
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
            response = mt5_client.place_market_order(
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


async def main():
    client = build_client()
    try:
        async with client:
            await run_listener(client, handle_message)
    finally:
        mt5_client.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
