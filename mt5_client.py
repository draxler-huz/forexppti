"""
Thin wrapper around the official `MetaTrader5` Python package.

Windows-only, and requires the Exness MT5 terminal to actually be running
and logged in on this same PC - this package talks to the terminal over
local shared memory, not over the network itself.
"""
import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timezone

import MetaTrader5 as mt5

import config
from risk_manager import SymbolConstraints

log = logging.getLogger(__name__)

# MT5's Python API is not safe to call from multiple threads at once, and
# every call is synchronous/blocking - calling it directly from an async
# handler would stall Telethon's event loop for however long MT5 takes to
# respond. A single-worker pool runs every MT5 call off the event loop while
# still serializing them against each other.
_mt5_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mt5")


class Mt5Client:
    def __init__(self):
        kwargs = {}
        if config.MT5_TERMINAL_PATH:
            kwargs["path"] = config.MT5_TERMINAL_PATH
        if config.MT5_LOGIN and config.MT5_PASSWORD and config.MT5_SERVER:
            kwargs["login"] = int(config.MT5_LOGIN)
            kwargs["password"] = config.MT5_PASSWORD
            kwargs["server"] = config.MT5_SERVER

        if not mt5.initialize(**kwargs):
            code, desc = mt5.last_error()
            raise RuntimeError(
                f"MT5 initialize() failed ({code}: {desc}). Is the Exness MT5 "
                f"terminal open and logged in on this PC?"
            )

        account = mt5.account_info()
        if account is None:
            raise RuntimeError(
                "MT5 connected but no account is logged in. Log into your "
                "demo account in the terminal first, or set MT5_LOGIN/"
                "MT5_PASSWORD/MT5_SERVER in .env."
            )

        if not mt5.symbol_select(config.MT5_SYMBOL, True):
            raise RuntimeError(
                f"Symbol '{config.MT5_SYMBOL}' not found/selectable. Check the "
                f"exact spelling (case-sensitive) in your terminal's Market Watch."
            )

        log.info(
            "MT5 connected: account=%s server=%s balance=%.2f %s",
            account.login,
            account.server,
            account.balance,
            account.currency,
        )

    def shutdown(self):
        mt5.shutdown()

    def get_balance(self) -> float:
        account = mt5.account_info()
        if account is None:
            raise RuntimeError("Lost connection to MT5 account.")
        return float(account.balance)

    def get_symbol_constraints(self, symbol: str) -> SymbolConstraints:
        info = mt5.symbol_info(symbol)
        if info is None:
            raise RuntimeError(f"Could not read symbol info for '{symbol}'.")
        return SymbolConstraints(
            contract_size=float(info.trade_contract_size),
            volume_min=float(info.volume_min),
            volume_max=float(info.volume_max),
            volume_step=float(info.volume_step),
        )

    def get_today_realized_pnl(self) -> float:
        """
        Sum of profit + swap + commission for every deal (open and close
        legs) since midnight UTC. This is realized P&L only - it does not
        include floating P&L on any still-open position, which is exactly
        what you want for a "how much have I actually lost today" check.
        """
        now = datetime.now(timezone.utc)
        today_start = datetime.combine(now.date(), time.min, tzinfo=timezone.utc)
        deals = mt5.history_deals_get(today_start, now)
        if deals is None:
            return 0.0
        return sum(d.profit + d.swap + d.commission for d in deals)

    def _pick_filling_mode(self, symbol: str) -> int:
        info = mt5.symbol_info(symbol)
        flags = info.filling_mode if info else 0
        # SYMBOL_FILLING_FOK = 1, SYMBOL_FILLING_IOC = 2 (bitmask)
        if flags & 2:
            return mt5.ORDER_FILLING_IOC
        if flags & 1:
            return mt5.ORDER_FILLING_FOK
        return mt5.ORDER_FILLING_RETURN

    def place_market_order(
        self,
        symbol: str,
        direction: str,  # "buy" or "sell"
        volume: float,
        stop_loss: float,
        take_profit: float,
    ) -> dict:
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            raise RuntimeError(f"No live tick for '{symbol}' - is the market open?")

        order_type = mt5.ORDER_TYPE_BUY if direction == "buy" else mt5.ORDER_TYPE_SELL
        price = tick.ask if direction == "buy" else tick.bid

        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": round(volume, 2),
            "type": order_type,
            "price": price,
            "sl": stop_loss,
            "tp": take_profit,
            "deviation": config.PRICE_DEVIATION_POINTS,
            "magic": config.MAGIC_NUMBER,
            "comment": "telegram-signal-bot",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self._pick_filling_mode(symbol),
        }

        result = mt5.order_send(request)
        if result is None:
            code, desc = mt5.last_error()
            raise RuntimeError(f"order_send returned None ({code}: {desc})")

        if result.retcode != mt5.TRADE_RETCODE_DONE:
            raise RuntimeError(
                f"Order rejected: retcode={result.retcode} comment={result.comment}"
            )

        return {
            "retcode": result.retcode,
            "order": result.order,
            "deal": result.deal,
            "volume": result.volume,
            "price": result.price,
            "comment": result.comment,
        }

    # --- async wrappers used from the Telethon event handler ---
    # Each runs the real (blocking) call on the dedicated MT5 thread above,
    # so it never blocks the asyncio event loop that Telethon relies on for
    # its own connection heartbeats.

    async def get_balance_async(self) -> float:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_mt5_executor, self.get_balance)

    async def get_symbol_constraints_async(self, symbol: str) -> SymbolConstraints:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_mt5_executor, self.get_symbol_constraints, symbol)

    async def get_today_realized_pnl_async(self) -> float:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_mt5_executor, self.get_today_realized_pnl)

    async def place_market_order_async(
        self, symbol: str, direction: str, volume: float, stop_loss: float, take_profit: float
    ) -> dict:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _mt5_executor,
            lambda: self.place_market_order(symbol, direction, volume, stop_loss, take_profit),
        )

    def _move_positions_to_breakeven(
        self,
        symbol: str,
        direction: str,
        trigger_price: float,
        breakeven_price: float,
    ) -> bool:
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            return False

        triggered = (
            tick.ask >= trigger_price
            if direction == "buy"
            else tick.bid <= trigger_price
        )
        if not triggered:
            return False

        positions = mt5.positions_get(symbol=symbol)
        if not positions:
            return True

        moved = False
        for position in positions:
            if position.magic != config.MAGIC_NUMBER:
                continue

            if direction == "buy" and position.sl > 0 and position.sl >= breakeven_price:
                continue
            if direction == "sell" and position.sl > 0 and position.sl <= breakeven_price:
                continue

            request = {
                "action": mt5.TRADE_ACTION_SLTP,
                "symbol": symbol,
                "position": position.ticket,
                "sl": breakeven_price,
                "tp": position.tp,
            }
            result = mt5.order_send(request)
            if result is not None and result.retcode == mt5.TRADE_RETCODE_DONE:
                log.info(
                    "Moved position %s to breakeven at %.3f after TP1 trigger %.3f",
                    position.ticket,
                    breakeven_price,
                    trigger_price,
                )
                moved = True
            else:
                code, desc = mt5.last_error()
                log.error(
                    "Failed to move position %s to breakeven: result=%s error=%s:%s",
                    position.ticket,
                    result,
                    code,
                    desc,
                )
        return True

    async def manage_breakeven_async(
        self,
        symbol: str,
        direction: str,
        trigger_price: float,
        breakeven_price: float,
    ) -> None:
        loop = asyncio.get_running_loop()
        for _ in range(24 * 60 * 60):
            handled = await loop.run_in_executor(
                _mt5_executor,
                lambda: self._move_positions_to_breakeven(
                    symbol,
                    direction,
                    trigger_price,
                    breakeven_price,
                ),
            )
            if handled:
                return
            await asyncio.sleep(1)
