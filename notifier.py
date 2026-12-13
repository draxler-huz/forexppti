"""
Sends trade-event alerts (TP1 hit, stop moved to breakeven, final target hit)
to a Telegram chat, using the SAME Telegram account/session the bot already
uses to read signals - no second bot token or login needed.

Disabled entirely (silently) if TELEGRAM_ALERT_CHAT isn't set in .env.
"""
import logging

import config

log = logging.getLogger("notifier")


async def send_alert(client, message: str) -> None:
    """
    Best-effort: a failed alert (chat not found, not a member/admin there,
    network hiccup, etc.) is logged and swallowed rather than raised, so a
    notification problem can never interrupt real trade management.
    """
    if not config.TELEGRAM_ALERT_CHAT:
        return
    try:
        await client.send_message(config.TELEGRAM_ALERT_CHAT, message)
    except Exception:
        log.exception("Failed to send Telegram alert (chat=%s)", config.TELEGRAM_ALERT_CHAT)
