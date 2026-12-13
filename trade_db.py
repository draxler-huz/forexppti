"""Durable storage for active trade plans and their management stage."""
import json
import sqlite3
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from risk_manager import Parcel, TradePlan

_database_path = "bot_state.db"


def configure_database(path: str) -> None:
    global _database_path
    _database_path = path


def _connect() -> sqlite3.Connection:
    connection = sqlite3.connect(_database_path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 10000")
    connection.execute("PRAGMA synchronous = FULL")
    return connection


def init_db() -> None:
    path = Path(_database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _connect() as connection:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS active_trades (
                trade_id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                signal_message_id INTEGER,
                position_ticket INTEGER UNIQUE,
                symbol TEXT NOT NULL,
                plan_json TEXT NOT NULL,
                stage TEXT NOT NULL,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(active_trades)")
        }
        if "signal_message_id" not in columns:
            connection.execute(
                "ALTER TABLE active_trades ADD COLUMN signal_message_id INTEGER"
            )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS active_trades_status_symbol
            ON active_trades(status, symbol)
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS active_trades_signal_message
            ON active_trades(signal_message_id, status)
            """
        )


def save_pending_trade(
    trade_id: str,
    plan: TradePlan,
    account_id: str,
    signal_message_id: int,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with _connect() as connection:
        connection.execute(
            """
            INSERT INTO active_trades
                (trade_id, account_id, signal_message_id, position_ticket, symbol, plan_json,
                 stage, status, updated_at)
            VALUES (?, ?, ?, NULL, ?, ?, 'OPEN', 'PENDING', ?)
            """,
            (
                trade_id,
                account_id,
                signal_message_id,
                plan.instrument,
                json.dumps(asdict(plan), separators=(",", ":")),
                now,
            ),
        )


def bind_position(trade_id: str, ticket: int, plan: TradePlan | None = None) -> None:
    values: tuple[Any, ...]
    if plan is None:
        values = (ticket, datetime.now(timezone.utc).isoformat(), trade_id)
        query = """
            UPDATE active_trades
            SET position_ticket = ?, status = 'ACTIVE', updated_at = ?
            WHERE trade_id = ?
        """
    else:
        values = (
            ticket,
            json.dumps(asdict(plan), separators=(",", ":")),
            datetime.now(timezone.utc).isoformat(),
            trade_id,
        )
        query = """
            UPDATE active_trades
            SET position_ticket = ?, plan_json = ?, status = 'ACTIVE', updated_at = ?
            WHERE trade_id = ?
        """
    with _connect() as connection:
        result = connection.execute(query, values)
        if result.rowcount != 1:
            raise RuntimeError(f"No pending trade found for trade id {trade_id}")


def update_trade_stage(trade_id: str, stage: str) -> None:
    with _connect() as connection:
        result = connection.execute(
            """
            UPDATE active_trades
            SET stage = ?, updated_at = ?
            WHERE trade_id = ? AND status = 'ACTIVE'
            """,
            (stage, datetime.now(timezone.utc).isoformat(), trade_id),
        )
        if result.rowcount != 1:
            raise RuntimeError(f"Could not update trade stage for {trade_id}")


def request_tp_update(signal_message_id: int, tp_number: int) -> dict[str, Any] | None:
    """Atomically queue a channel-reported TP action for its active trade."""
    with _connect() as connection:
        row = connection.execute(
            """
            SELECT trade_id, stage, status
            FROM active_trades
            WHERE signal_message_id = ? AND status IN ('PENDING', 'ACTIVE')
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (signal_message_id,),
        ).fetchone()
        if row is None:
            return None

        trade_id = row["trade_id"]
        current_stage = row["stage"]
        target_stage = None
        if tp_number == 1 and current_stage == "OPEN":
            target_stage = "FORCE_TP1"
        elif tp_number == 2 and current_stage == "TP1_DONE":
            target_stage = "FORCE_TP2"
        elif tp_number >= 3 and current_stage != "FORCE_CLOSE":
            target_stage = "FORCE_CLOSE"

        if target_stage is None:
            return {
                "trade_id": trade_id,
                "stage": current_stage,
                "accepted": False,
            }

        connection.execute(
            """
            UPDATE active_trades
            SET stage = ?, updated_at = ?
            WHERE trade_id = ? AND status IN ('PENDING', 'ACTIVE')
            """,
            (target_stage, datetime.now(timezone.utc).isoformat(), trade_id),
        )
        return {
            "trade_id": trade_id,
            "stage": target_stage,
            "accepted": True,
        }


def request_trade_cancellation(signal_message_id: int) -> dict[str, Any] | None:
    """Queue an immediate close for a persisted signal that was cancelled."""
    with _connect() as connection:
        row = connection.execute(
            """
            SELECT trade_id, stage
            FROM active_trades
            WHERE signal_message_id = ? AND status IN ('PENDING', 'ACTIVE')
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (signal_message_id,),
        ).fetchone()
        if row is None:
            return None

        trade_id = row["trade_id"]
        if row["stage"] == "CANCELLED":
            return {"trade_id": trade_id, "accepted": False}

        connection.execute(
            """
            UPDATE active_trades
            SET stage = 'CANCELLED', updated_at = ?
            WHERE trade_id = ? AND status IN ('PENDING', 'ACTIVE')
            """,
            (datetime.now(timezone.utc).isoformat(), trade_id),
        )
        return {"trade_id": trade_id, "accepted": True}


def mark_trade_review(trade_id: str, ticket: int | None = None) -> None:
    with _connect() as connection:
        result = connection.execute(
            """
            UPDATE active_trades
            SET position_ticket = COALESCE(?, position_ticket),
                stage = 'REVIEW',
                status = 'REVIEW',
                updated_at = ?
            WHERE trade_id = ?
            """,
            (ticket, datetime.now(timezone.utc).isoformat(), trade_id),
        )
        if result.rowcount != 1:
            raise RuntimeError(f"Could not mark trade {trade_id} for review")


def complete_trade(trade_id: str) -> None:
    with _connect() as connection:
        connection.execute(
            "DELETE FROM active_trades WHERE trade_id = ?",
            (trade_id,),
        )


def has_active_trade_for_symbol(symbol: str) -> bool:
    with _connect() as connection:
        row = connection.execute(
            """
            SELECT 1 FROM active_trades
            WHERE symbol = ? AND status IN ('PENDING', 'ACTIVE')
            LIMIT 1
            """,
            (symbol,),
        ).fetchone()
    return row is not None


def load_active_trades() -> list[dict[str, Any]]:
    with _connect() as connection:
        rows = connection.execute(
            """
            SELECT trade_id, account_id, signal_message_id, position_ticket, symbol,
                   plan_json, stage, status, updated_at
            FROM active_trades
            WHERE status IN ('PENDING', 'ACTIVE')
            ORDER BY updated_at
            """
        ).fetchall()

    return [
        {
            "trade_id": row["trade_id"],
            "account_id": row["account_id"],
            "signal_message_id": row["signal_message_id"],
            "position_ticket": row["position_ticket"],
            "symbol": row["symbol"],
            "plan": _decode_plan(row["plan_json"]),
            "stage": row["stage"],
            "status": row["status"],
            "updated_at": row["updated_at"],
        }
        for row in rows
    ]


def _decode_plan(value: str) -> TradePlan:
    data = json.loads(value)
    data["parcels"] = [Parcel(**parcel) for parcel in data["parcels"]]
    return TradePlan(**data)
