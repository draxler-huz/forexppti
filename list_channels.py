"""
Stand-alone helper: lists every chat/channel/group your logged-in Telegram
account is a member of, with the exact ID to put in TELEGRAM_CHANNEL.

Use this when the channel has a stylized/fancy display name (bold Unicode,
emoji, etc.) or no public @username - Telethon can't resolve a channel by
its display title, only by @username or numeric ID, so this is how you find
the right value for .env.

Usage: python list_channels.py
Requires: an existing session (run generate_session.py or main.py/
check_setup.py at least once first, so you're already logged in).
"""
import asyncio

from telethon import TelegramClient

import config
from telegram_listener import SESSION_NAME


async def main():
    client = TelegramClient(SESSION_NAME, config.TELEGRAM_API_ID, config.TELEGRAM_API_HASH)
    await client.connect()
    if not await client.is_user_authorized():
        print("Not logged in yet. Run generate_session.py or check_setup.py first.")
        await client.disconnect()
        return

    print("\nChannels and groups you're a member of:\n")
    async for dialog in client.iter_dialogs():
        if dialog.is_channel or dialog.is_group:
            print(f"  {dialog.name!r:50s}  ->  TELEGRAM_CHANNEL={dialog.id}")

    print(
        "\nCopy the numeric TELEGRAM_CHANNEL= value next to your signals channel "
        "above into your .env file (replacing whatever is there now), then re-run "
        "check_setup.py."
    )
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
