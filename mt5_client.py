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


class OrderRejected(RuntimeError):
    """
    Raised only when the broker gave a DEFINITIVE answer that the order was
    NOT accepted (a real retcode, not TRADE_RETCODE_DONE) - e.g. "No money"
    (insufficient margin), invalid stops, market closed. The caller can treat
    this as a clean, certain failure (no order, no position) rather than the
    "we don't know what happened" case (a dropped connection, a timeout,
    order_send() returning None) that genuinely needs broker reconciliation.
    """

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
        self._initialize_kwargs = kwargs

        self._initialize_connection()

    def _initialize_connection(self) -> None:
        if not mt5.initialize(**self._initialize_kwargs):
            code, desc = mt5.last_error()
            raise RuntimeError(
                f"MT5 initialize() failed ({code}: {desc}). Is the Exness MT5 "
                f"terminal open and logged in on this PC?"
            )
        account = mt5.account_info()
        if account is None:
            mt5.shutdown()
            raise RuntimeError(
                "MT5 connected but no account is logged in. Log into your "
                "demo account in the terminal first, or set MT5_LOGIN/"
                "MT5_PASSWORD/MT5_SERVER in .env."
            )
        if not mt5.symbol_select(config.MT5_SYMBOL, True):
            mt5.shutdown()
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

    def _ensure_connection(self) -> None:
        terminal = mt5.terminal_info()
        account = mt5.account_info()
        if terminal is not None and account is not None:
            if not getattr(terminal, "connected", True):
                raise RuntimeError("MT5 terminal is disconnected from the broker.")
            return
        log.warning("MT5 terminal disconnected; attempting to reconnect.")
        mt5.shutdown()
        self._initialize_connection()
        terminal = mt5.terminal_info()
        if terminal is None or not getattr(terminal, "connected", True):
            raise RuntimeError("MT5 reinitialized but is still disconnected from the broker.")
        log.info("MT5 connection restored.")

    def _bot_positions(self):
        self._ensure_connection()
        positions = mt5.positions_get()
        if positions is None:
            code, desc = mt5.last_error()
            raise RuntimeError(f"Could not read MT5 positions ({code}: {desc})")
        return tuple(
            position for position in positions
            if position.magic == config.MAGIC_NUMBER
        )

    def _position_by_ticket(self, ticket: int):
        self._ensure_connection()
        positions = mt5.positions_get(ticket=ticket)
        if positions is None:
            code, desc = mt5.last_error()
            raise RuntimeError(f"Could not read position {ticket} ({code}: {desc})")
        return positions[0] if positions else None

    def find_position_for_trade(self, trade_id: str, symbol: str):
        return next(
            (
                position for position in self._bot_positions()
                if position.symbol == symbol
                and trade_id in (position.comment or "")
            ),
            None,
        )

    def bot_positions(self):
        return self._bot_positions()

    def _position_snapshot(self, ticket: int):
        position = self._position_by_ticket(ticket)
        if position is None:
            return None, None
        tick = mt5.symbol_info_tick(position.symbol)
        if tick is None:
            code, desc = mt5.last_error()
            raise RuntimeError(f"Could not read tick for {position.symbol} ({code}: {desc})")
        price = tick.bid if position.type == mt5.POSITION_TYPE_BUY else tick.ask
        return position, float(price)

    def shutdown(self):
        mt5.shutdown()

    async def shutdown_async(self) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(_mt5_executor, self.shutdown)

    def get_balance(self) -> float:
        self._ensure_connection()
        account = mt5.account_info()
        if account is None:
            raise RuntimeError("Lost connection to MT5 account.")
        return float(account.balance)

    def get_account_id(self) -> str:
        self._ensure_connection()
        account = mt5.account_info()
        if account is None:
            raise RuntimeError("Lost connection to MT5 account.")
        return f"{account.login}@{account.server}"

    def get_symbol_constraints(self, symbol: str) -> SymbolConstraints:
        self._ensure_connection()
        info = mt5.symbol_info(symbol)
        if info is None:
            raise RuntimeError(f"Could not read symbol info for '{symbol}'.")
        return SymbolConstraints(
            contract_size=float(info.trade_contract_size),
            volume_min=float(info.volume_min),
            volume_max=float(info.volume_max),
            volume_step=float(info.volume_step),
        )

    def get_free_margin(self) -> float:
        self._ensure_connection()
        account = mt5.account_info()
        if account is None:
            raise RuntimeError("Lost connection to MT5 account.")
        return float(account.margin_free)

    def get_required_margin(self, symbol: str, direction: str, volume: float) -> float:
        """
        Asks the broker (via order_calc_margin) how much margin `volume` lots
        of `symbol` would actually require right now, at the live price -
        this is the exact number MT5 itself will check before accepting an
        order, so checking it ourselves first lets us reject cleanly (no
        pending trade ever created) instead of discovering "No money" only
        after attempting a real order_send.
        """
        self._ensure_connection()
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            raise RuntimeError(f"No live tick for '{symbol}' - is the market open?")
        order_type = mt5.ORDER_TYPE_BUY if direction == "buy" else mt5.ORDER_TYPE_SELL
        price = tick.ask if direction == "buy" else tick.bid
        margin = mt5.order_calc_margin(order_type, symbol, volume, price)
        if margin is None:
            code, desc = mt5.last_error()
            raise RuntimeError(f"Could not calculate required margin ({code}: {desc})")
        return float(margin)

    def get_tick(self, symbol: str):
        self._ensure_connection()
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
        self._ensure_connection()
        now = datetime.now(timezone.utc)
        today_start = datetime.combine(now.date(), time.min, tzinfo=timezone.utc)
        deals = mt5.history_deals_get(today_start, now)
        if deals is None:
            return 0.0
        return sum(d.profit + d.swap + d.commission for d in deals)

    def _pick_filling_mode(self, symbol: str) -> int:
        self._ensure_connection()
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
        comment: str = "telegram-signal-bot",
    ) -> dict:
        self._ensure_connection()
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
            "comment": comment[:31],
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self._pick_filling_mode(symbol),
        }

        result = mt5.order_send(request)
        if result is None:
            code, desc = mt5.last_error()
            raise RuntimeError(f"order_send returned None ({code}: {desc})")

        if result.retcode != mt5.TRADE_RETCODE_DONE:
            raise OrderRejected(
                f"Order rejected: retcode={result.retcode} comment={result.comment}"
            )

        matching_positions = [
            item for item in self._bot_positions()
            if item.symbol == symbol
            and item.type == (
                mt5.POSITION_TYPE_BUY if direction == "buy" else mt5.POSITION_TYPE_SELL
            )
        ]
        position = next(
            (item for item in matching_positions if comment in (item.comment or "")),
            matching_positions[0] if len(matching_positions) == 1 else None,
        )
        return {
            "retcode": result.retcode,
            "order": result.order,
            "deal": result.deal,
            "position_ticket": position.ticket if position else None,
            "position_volume": float(position.volume) if position else None,
            "volume": result.volume,
            "price": result.price,
            "comment": result.comment,
        }

    def has_open_positions(self, symbol: str) -> bool:
        """
        True only if THIS BOT already has a position open on `symbol`
        (filtered by MAGIC_NUMBER) - a manual trade you place yourself on the
        same symbol has magic=0 and is correctly ignored here, so it can run
        alongside the bot's own trade without blocking new signals.
        """
        self._ensure_connection()
        positions = mt5.positions_get(symbol=symbol, magic=config.MAGIC_NUMBER)
        if positions is None:
            code, desc = mt5.last_error()
            raise RuntimeError(f"Could not read open positions ({code}: {desc})")
        return bool(positions)

    def _close_partial_position(self, position, direction: str, volume: float) -> None:
        self._ensure_connection()
        ticket = position.ticket
        position = self._position_by_ticket(ticket)
        if position is None:
            raise RuntimeError(f"Position {ticket} is no longer open.")
        if volume <= 0 or volume > position.volume + 1e-9:
            raise ValueError(
                f"Invalid close volume {volume}; position {position.ticket} has {position.volume}."
            )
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
        self._ensure_connection()
        ticket = position.ticket
        position = self._position_by_ticket(ticket)
        if position is None:
            raise RuntimeError(f"Position {ticket} is no longer open.")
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

    async def get_account_id_async(self) -> str:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_mt5_executor, self.get_account_id)

    async def get_symbol_constraints_async(self, symbol: str) -> SymbolConstraints:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_mt5_executor, self.get_symbol_constraints, symbol)

    async def get_free_margin_async(self) -> float:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_mt5_executor, self.get_free_margin)

    async def get_required_margin_async(self, symbol: str, direction: str, volume: float) -> float:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _mt5_executor, self.get_required_margin, symbol, direction, volume
        )

    async def get_tick_async(self, symbol: str):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_mt5_executor, self.get_tick, symbol)

    async def get_today_realized_pnl_async(self) -> float:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_mt5_executor, self.get_today_realized_pnl)

    async def place_market_order_async(
        self,
        symbol: str,
        direction: str,
        volume: float,
        stop_loss: float,
        take_profit: float,
        comment: str = "telegram-signal-bot",
    ) -> dict:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _mt5_executor,
            lambda: self.place_market_order(
                symbol, direction, volume, stop_loss, take_profit, comment
            ),
        )

    async def has_open_positions_async(self, symbol: str) -> bool:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _mt5_executor, self.has_open_positions, symbol
        )

    async def get_bot_positions_async(self):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_mt5_executor, self._bot_positions)

    async def find_position_for_trade_async(self, trade_id: str, symbol: str):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _mt5_executor, self.find_position_for_trade, trade_id, symbol
        )

    async def position_snapshot_async(self, ticket: int):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _mt5_executor, self._position_snapshot, ticket
        )

    async def close_partial_position_async(
        self, ticket: int, direction: str, volume: float
    ) -> None:
        loop = asyncio.get_running_loop()

        def close() -> None:
            position = self._position_by_ticket(ticket)
            if position is None:
                raise RuntimeError(f"Position {ticket} is no longer open.")
            self._close_partial_position(position, direction, volume)

        await loop.run_in_executor(_mt5_executor, close)

    async def move_position_stop_async(
        self, ticket: int, direction: str, stop: float
    ) -> None:
        loop = asyncio.get_running_loop()

        def move() -> None:
            position = self._position_by_ticket(ticket)
            if position is None:
                raise RuntimeError(f"Position {ticket} is no longer open.")
            self._move_position_stop(position, stop, direction)

        await loop.run_in_executor(_mt5_executor, move)
