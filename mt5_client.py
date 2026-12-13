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
from risk_manager import SymbolConstraints, TradePlan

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

    def get_tick(self, symbol: str):
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            raise RuntimeError(f"No live tick for '{symbol}'.")
        return tick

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
            "volume": volume,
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

    def has_open_positions(self, symbol: str) -> bool:
        positions = mt5.positions_get(symbol=symbol)
        if positions is None:
            code, desc = mt5.last_error()
            raise RuntimeError(f"Could not read open positions ({code}: {desc})")
        return bool(positions)

    def _matching_position(self, symbol: str, direction: str):
        positions = mt5.positions_get(symbol=symbol)
        if positions is None:
            code, desc = mt5.last_error()
            raise RuntimeError(f"Could not read open positions ({code}: {desc})")
        expected_type = mt5.POSITION_TYPE_BUY if direction == "buy" else mt5.POSITION_TYPE_SELL
        return next(
            (
                position for position in positions
                if position.magic == config.MAGIC_NUMBER
                and position.type == expected_type
            ),
            None,
        )

    def _trigger_reached(self, symbol: str, direction: str, target: float) -> bool:
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            return False
        return tick.bid >= target if direction == "buy" else tick.ask <= target

    def _close_partial_position(self, position, direction: str, volume: float) -> None:
        tick = mt5.symbol_info_tick(position.symbol)
        if tick is None:
            raise RuntimeError(f"No live tick for '{position.symbol}'.")

        closing_buy = direction == "sell"
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": position.symbol,
            "position": position.ticket,
            "volume": volume,
            "type": mt5.ORDER_TYPE_BUY if closing_buy else mt5.ORDER_TYPE_SELL,
            "price": tick.ask if closing_buy else tick.bid,
            "deviation": config.PRICE_DEVIATION_POINTS,
            "magic": config.MAGIC_NUMBER,
            "comment": "telegram-signal-bot",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self._pick_filling_mode(position.symbol),
        }
        result = mt5.order_send(request)
        if result is None:
            code, desc = mt5.last_error()
            raise RuntimeError(f"Partial close failed ({code}: {desc})")
        if result.retcode != mt5.TRADE_RETCODE_DONE:
            raise RuntimeError(
                f"Partial close rejected: retcode={result.retcode} comment={result.comment}"
            )
        log.info(
            "Closed %.2f lots of position %s at TP tranche",
            volume,
            position.ticket,
        )

    def _move_position_stop(self, position, new_stop: float, direction: str) -> None:
        old_stop = float(position.sl or 0)
        improves_stop = (
            new_stop > old_stop if direction == "buy"
            else old_stop == 0 or new_stop < old_stop
        )
        if not improves_stop:
            return

        request = {
            "action": mt5.TRADE_ACTION_SLTP,
            "symbol": position.symbol,
            "position": position.ticket,
            "sl": new_stop,
            "tp": position.tp,
        }
        result = mt5.order_send(request)
        if result is None:
            code, desc = mt5.last_error()
            raise RuntimeError(f"Stop update failed ({code}: {desc})")
        if result.retcode != mt5.TRADE_RETCODE_DONE:
            raise RuntimeError(
                f"Stop update rejected: retcode={result.retcode} comment={result.comment}"
            )
        log.info(
            "Moved position %s stop from %.3f to %.3f",
            position.ticket,
            old_stop,
            new_stop,
        )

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

    async def get_tick_async(self, symbol: str):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_mt5_executor, self.get_tick, symbol)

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

    async def has_open_positions_async(self, symbol: str) -> bool:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _mt5_executor, self.has_open_positions, symbol
        )

    async def _wait_for_target(self, plan: TradePlan, target: float) -> bool:
        loop = asyncio.get_running_loop()
        while True:
            status = await loop.run_in_executor(
                _mt5_executor,
                lambda: (
                    self._matching_position(plan.instrument, plan.direction),
                    self._trigger_reached(plan.instrument, plan.direction, target),
                ),
            )
            position, reached = status
            if position is None:
                return False
            if reached:
                return True
            await asyncio.sleep(1)

    async def _manage_target(
        self,
        plan: TradePlan,
        target: float,
        tranche_volume: float | None,
        new_stop: float | None,
    ) -> bool:
        if not await self._wait_for_target(plan, target):
            return False

        loop = asyncio.get_running_loop()
        if tranche_volume is not None:
            position = await loop.run_in_executor(
                _mt5_executor,
                self._matching_position,
                plan.instrument,
                plan.direction,
            )
            if position is None:
                return False
            await loop.run_in_executor(
                _mt5_executor,
                self._close_partial_position,
                position,
                plan.direction,
                tranche_volume,
            )

        if new_stop is not None:
            position = await loop.run_in_executor(
                _mt5_executor,
                self._matching_position,
                plan.instrument,
                plan.direction,
            )
            if position is not None:
                await loop.run_in_executor(
                    _mt5_executor,
                    self._move_position_stop,
                    position,
                    new_stop,
                    plan.direction,
                )
        return True

    async def manage_trade_async(self, plan: TradePlan, on_event=None) -> None:
        """
        on_event, if given, is an async callable: await on_event(message_str).
        Called at each management milestone (TP1 hit + breakeven, final
        target hit) so the caller can relay it somewhere (e.g. a Telegram
        alert) without this class needing to know anything about Telegram.
        Any exception from on_event is logged and swallowed - a notification
        failure must never stop real trade management.
        """
        async def notify(message: str) -> None:
            if on_event is None:
                return
            try:
                await on_event(message)
            except Exception:
                log.exception("on_event callback failed for a trade management notification")

        if len(plan.parcels) <= 1:
            return

        first_tranche = plan.parcels[0]
        if not await self._manage_target(
            plan,
            first_tranche.take_profit,
            first_tranche.volume,
            plan.entry,
        ):
            return

        await notify(
            f"✅ TP1 HIT on {plan.instrument}!\n"
            f"Closed {first_tranche.volume:.2f} lots at {first_tranche.take_profit:.3f}\n"
            f"Stop loss moved to breakeven ({plan.entry:.3f})\n"
            f"Bot is now managing the runner."
        )

        second_tranche = next(
            (
                parcel for parcel in plan.parcels[1:]
                if parcel.take_profit == plan.trail_trigger
            ),
            None,
        )
        if plan.trail_trigger is not None:
            reached = await self._manage_target(
                plan,
                plan.trail_trigger,
                second_tranche.volume if second_tranche else None,
                plan.trail_stop,
            )
            if reached:
                await notify(
                    f"\U0001f3c1 Target hit on {plan.instrument} at {plan.trail_trigger:.3f}. "
                    f"Trade management complete."
                )
