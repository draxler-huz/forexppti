"""
Stand-alone sanity check for both halves of the pipeline - safe to run
anytime, including while the market is closed, since it never places an
order. Run this BEFORE main.py, especially the first time.

Usage: python check_setup.py
"""
import asyncio
import sys

import config


def ok(msg):
    print(f"  [OK]   {msg}")


def fail(msg):
    print(f"  [FAIL] {msg}")


async def check_telegram():
    print("\n--- Telegram ---")
    try:
        from telethon import TelegramClient
    except ImportError:
        fail("telethon is not installed. Run: pip install -r requirements.txt")
        return False

    client = TelegramClient(
        "telegram_session",
        config.TELEGRAM_API_ID,
        config.TELEGRAM_API_HASH,
    )
    client.session.save_entities = False
    try:
        await client.start(phone=config.TELEGRAM_PHONE)
        ok("Logged in (if this is the first run, you were prompted for a code above)")

        me = await client.get_me()
        ok(f"Connected as: {me.first_name} (@{me.username or me.id})")

        try:
            entity = await client.get_entity(config.TELEGRAM_CHANNEL)
            ok(f"Found channel: {getattr(entity, 'title', config.TELEGRAM_CHANNEL)}")
        except Exception as e:
            fail(f"Could not find channel '{config.TELEGRAM_CHANNEL}': {e}")
            fail("Check TELEGRAM_CHANNEL in .env - use the @username or numeric ID, "
                 "and make sure you (this Telegram account) are actually a member/follower.")
            return False

        try:
            messages = await client.get_messages(entity, limit=3)
            if messages:
                ok(f"Read {len(messages)} recent message(s) from the channel. Most recent "
                   f"message preview:\n          {messages[0].raw_text[:120]!r}")
            else:
                fail("Channel found but has no messages yet, or none are readable.")
        except Exception as e:
            fail(f"Found the channel but could not read messages: {e}")
            return False

        return True
    except Exception as e:
        fail(f"Telegram login failed: {e}")
        return False
    finally:
        await client.disconnect()


def check_mt5():
    print("\n--- MT5 / Exness ---")
    try:
        import MetaTrader5 as mt5
    except ImportError:
        fail("MetaTrader5 package is not installed, or you're not on Windows.")
        fail("Run: pip install -r requirements.txt  (Windows only)")
        return False

    kwargs = {}
    if config.MT5_TERMINAL_PATH:
        kwargs["path"] = config.MT5_TERMINAL_PATH
    if config.MT5_LOGIN and config.MT5_PASSWORD and config.MT5_SERVER:
        kwargs["login"] = int(config.MT5_LOGIN)
        kwargs["password"] = config.MT5_PASSWORD
        kwargs["server"] = config.MT5_SERVER

    if not mt5.initialize(**kwargs):
        code, desc = mt5.last_error()
        fail(f"mt5.initialize() failed ({code}: {desc})")
        fail("Is the Exness MT5 terminal open on this PC?")
        return False
    ok("mt5.initialize() succeeded - terminal found")

    account = mt5.account_info()
    if account is None:
        fail("No account logged in. Log into your demo account in the terminal, then retry.")
        mt5.shutdown()
        return False
    ok(f"Account {account.login} on {account.server} - balance {account.balance:.2f} {account.currency}")
    if "demo" in account.server.lower() or "trial" in account.server.lower():
        ok("Server name suggests this is a DEMO account - good for testing.")
    else:
        fail("Server name does NOT look like a demo account. Double-check before running "
             "main.py with DRY_RUN=false.")

    if not mt5.symbol_select(config.MT5_SYMBOL, True):
        fail(f"Symbol '{config.MT5_SYMBOL}' not found. Check the exact spelling "
             f"(case-sensitive) against your terminal's Market Watch.")
        mt5.shutdown()
        return False
    ok(f"Symbol '{config.MT5_SYMBOL}' selected in Market Watch")

    info = mt5.symbol_info(config.MT5_SYMBOL)
    ok(f"Contract size: {info.trade_contract_size} | "
       f"volume min/max/step: {info.volume_min}/{info.volume_max}/{info.volume_step}")

    tick = mt5.symbol_info_tick(config.MT5_SYMBOL)
    if tick is None or tick.bid == 0:
        fail("No live tick available right now - expected if the market is currently "
             "closed (e.g. weekend). This will resolve once it reopens; everything "
             "else above still confirms the connection is good.")
    else:
        ok(f"Latest tick: bid={tick.bid} ask={tick.ask}")

    mt5.shutdown()
    return True


async def main():
    print("Checking your setup. Nothing here places any trade.")
    telegram_ok = await check_telegram()
    mt5_ok = check_mt5()

    print("\n--- Summary ---")
    print(f"  Telegram: {'OK' if telegram_ok else 'NEEDS ATTENTION'}")
    print(f"  MT5:      {'OK' if mt5_ok else 'NEEDS ATTENTION'}")
    if telegram_ok and mt5_ok:
        print("\nBoth halves look good. You can run main.py with DRY_RUN=true to watch "
              "it parse and size real signals without placing orders.")
    else:
        print("\nFix the FAIL lines above before running main.py.")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
