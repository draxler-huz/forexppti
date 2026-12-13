"""
Listens to a Telegram channel the user FOLLOWS (not owns/admins), using
their own Telegram account via Telethon. A bot token cannot read a channel
unless it has been added as an admin, so this logs in as the user instead.

The very first run will prompt for a login code sent to TELEGRAM_PHONE via
Telegram (and a 2FA password if enabled). After that, a session file
(telegram_session.session) stores the login so it won't ask again.
"""
import logging

from telethon import TelegramClient, events

import config

log = logging.getLogger(__name__)

SESSION_NAME = "telegram_session"


def build_client() -> TelegramClient:
    client = TelegramClient(
        SESSION_NAME,
        config.TELEGRAM_API_ID,
        config.TELEGRAM_API_HASH,
    )
    client.session.save_entities = False
    return client


async def run_listener(client: TelegramClient, on_message, on_deleted_message=None):
    """
    on_message: async callable(
        message_id: int, sent_at: datetime, text: str, reply_to_message_id: int | None
    ) -> None,
    invoked for every new message posted in the configured channel.
    sent_at is timezone-aware UTC, as Telethon provides it.
    on_deleted_message: async callable(message_id: int) -> None, invoked for
    each deleted message ID reported for the configured channel.
    """
    await client.start(phone=config.TELEGRAM_PHONE)
    log.info("Telegram login OK. Watching channel: %s", config.TELEGRAM_CHANNEL)

    @client.on(events.NewMessage(chats=config.TELEGRAM_CHANNEL))
    async def _handler(event):
        text = event.raw_text or ""
        log.info("New channel message id=%s (%d chars)", event.id, len(text))
        try:
            await on_message(
                event.id,
                event.date,
                text,
                event.message.reply_to_msg_id,
            )
        except Exception:
            log.exception("Error handling message id=%s", event.id)

    if on_deleted_message is not None:
        @client.on(events.MessageDeleted(chats=config.TELEGRAM_CHANNEL))
        async def _deleted_handler(event):
            for deleted_id in event.deleted_ids:
                try:
                    await on_deleted_message(deleted_id)
                except Exception:
                    log.exception("Error handling deleted message id=%s", deleted_id)

    await client.run_until_disconnected()
