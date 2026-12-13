"""
Stand-alone Telegram login via QR code instead of an SMS/app code.

Useful if you can't receive the SMS code to TELEGRAM_PHONE (no phone handy,
Telegram's cooldown after a few failed attempts, etc.) - scan the QR with
Telegram on any phone that's already logged into the account you want this
bot to use, and it creates the exact same session file main.py expects, so
main.py/check_setup.py won't ask you to log in again afterward.

Usage: python generate_session.py
Requires: pip install qrcode  (not in requirements.txt by default, since
most people will use the normal phone-code login in main.py/check_setup.py
instead - install it only if you need this QR path.)

If you already tried the phone-code login and it failed/looped, delete any
existing telegram_session.session (and .session-journal, if present) in this
folder first - a half-finished session file can interfere with a fresh login.
"""
import asyncio

import qrcode
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError

import config
from telegram_listener import SESSION_NAME


async def main():
    # Must match the session name telegram_listener.py/main.py use, or this
    # login won't actually be picked up when you run the bot.
    client = TelegramClient(SESSION_NAME, config.TELEGRAM_API_ID, config.TELEGRAM_API_HASH)

    # Deliberately NOT using "async with client:" here - Telethon's
    # TelegramClient.__aenter__ calls client.start(), which immediately
    # kicks off the normal interactive phone-code login (asking for your
    # phone number) before qr_login() ever gets a chance to run. Connecting
    # manually instead goes straight to the QR flow.
    await client.connect()

    try:
        qr_login = await client.qr_login()

        qr = qrcode.QRCode(border=1)
        qr.add_data(qr_login.url)
        qr.make(fit=True)
        print("\nScan the QR code below using Telegram on your phone:")
        print("(Telegram app > Settings > Devices > Link Desktop Device)\n")
        qr.print_ascii(invert=True)

        try:
            await qr_login.wait()
            print("\nScan successful! Session file saved as '%s.session'." % SESSION_NAME)
        except SessionPasswordNeededError:
            password = input("Two-step verification password required: ")
            await client.sign_in(password=password)
            print("\nTwo-step verification passed! Session file saved as '%s.session'." % SESSION_NAME)

        me = await client.get_me()
        if me:
            print(f"Logged in as: {me.first_name} (@{me.username})")
            print("You can now run check_setup.py or main.py - it won't ask you to log in again.")
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
