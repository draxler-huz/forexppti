"""
Evaluates signals and allocates a literal 0.01 lot trade for every TP.
"""
from datetime import datetime, timezone
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import List

from signal_parser import Signal

MAX_RISK_PERCENT = 5.0


@dataclass
class SymbolConstraints:
    contract_size: float
    volume_min: float
    volume_max: float
    volume_step: float


@dataclass
class Parcel:
    volume: float
    take_profit: float


@dataclass
class TradePlan:
    instrument: str
    direction: str
    entry: float
    stop_loss: float
    risk_reward: float
    total_volume: float
    risk_amount: float
    final_take_profit: float
    parcels: List[Parcel] = field(default_factory=list)
    trail_trigger: float | None = None
    trail_stop: float | None = None
    minimum_lot_fallback: bool = False


def is_signal_fresh(sent_at: datetime, max_age_minutes: int) -> tuple[bool, float]:
    now = datetime.now(timezone.utc)
    sent_at_utc = (
        sent_at.replace(tzinfo=timezone.utc)
        if sent_at.tzinfo is None
        else sent_at.astimezone(timezone.utc)
    )
    age_seconds = (now - sent_at_utc).total_seconds()
    return age_seconds <= max_age_minutes * 60, age_seconds


def is_price_valid(
    direction: str,
    signal_entry: float,
    tp1: float,
    current_bid: float,
    current_ask: float,
    tolerance: float = 0.5,
) -> tuple[bool, float | None]:
    if direction == "buy":
        execution_price = current_ask
        if execution_price > signal_entry + tolerance:
            return False, None
        if execution_price >= tp1:
            return False, None
        return True, execution_price

    if direction == "sell":
        execution_price = current_bid
        if execution_price < signal_entry - tolerance:
            return False, None
        if execution_price <= tp1:
            return False, None
        return True, execution_price

    return False, None


def _volume_units(volume: float, step: float, rounding: str) -> int:
    return int(
        (Decimal(str(volume)) / Decimal(str(step))).to_integral_value(rounding=rounding)
    )


def volume_matches_trade_stage(plan: TradePlan, volume: float, step: float) -> bool:
    expected = [plan.total_volume]
    if len(plan.parcels) >= 2:
        expected.append(plan.total_volume - plan.parcels[0].volume)
    if len(plan.parcels) >= 3:
        expected.append(
            plan.total_volume - plan.parcels[0].volume - plan.parcels[1].volume
        )
    return any(abs(volume - planned) <= step / 4 for planned in expected)


def calculate_trailing_stop(direction: str, current_price: float, distance: float) -> float:
    if distance <= 0:
        raise ValueError("Trailing distance must be greater than zero.")
    if direction == "buy":
        return current_price - distance
    if direction == "sell":
        return current_price + distance
    raise ValueError(f"Unsupported trade direction: {direction}")


def stop_is_at_or_better_than(direction: str, current_stop: float, target_stop: float) -> bool:
    if current_stop <= 0:
        return False
    if direction == "buy":
        return current_stop >= target_stop - 1e-5
    if direction == "sell":
        return current_stop <= target_stop + 1e-5
    raise ValueError(f"Unsupported trade direction: {direction}")


def evaluate_signal(
    signal: Signal,
    account_balance: float,
    min_risk_reward: float,
    risk_percent: float,
    constraints: SymbolConstraints,
    execution_entry: float | None = None,
    max_stop_distance: float = 15.0,
    min_lot_risk_multiple: float = 0.0,
    trace: list[str] | None = None,
) -> TradePlan | None:
    
    def note(msg: str) -> None:
        if trace is not None:
            trace.append(msg)

    if not signal.targets or constraints.volume_step <= 0 or constraints.contract_size <= 0:
        note("no targets, or invalid symbol constraints")
        return None

    entry = execution_entry if execution_entry is not None else signal.entry
    stop_loss = signal.stop_loss
    risk_distance = abs(entry - stop_loss)
    
    note(f"entry={entry} stop_loss={stop_loss} risk_distance={risk_distance:.3f}")
    if risk_distance <= 0 or risk_distance > max_stop_distance:
        note("REJECTED: risk_distance is 0 or exceeds max_stop_distance")
        return None

    if signal.direction == "buy":
        if stop_loss >= entry or any(target <= entry for target in signal.targets[:3]):
            note("REJECTED: stop loss or target on wrong side (buy)")
            return None
    elif signal.direction == "sell":
        if stop_loss <= entry or any(target >= entry for target in signal.targets[:3]):
            note("REJECTED: stop loss or target on wrong side (sell)")
            return None
    else:
        note("REJECTED: unrecognized direction")
        return None

    # --- LITERAL BASKET STRATEGY ---
    # We ignore risk_percent entirely. We just use the minimum lot size (0.01)
    # for every single TP in the signal.
    
    lot_size = constraints.volume_min
    parcels = []
    total_volume = 0.0
    weighted_reward = 0.0

    for target in signal.targets:
        parcels.append(Parcel(volume=lot_size, take_profit=target))
        total_volume += lot_size
        weighted_reward += lot_size * abs(target - entry)

    # Calculate total risk
    total_risk = total_volume * constraints.contract_size * risk_distance
    
    if total_risk == 0:
        return None
        
    risk_reward = weighted_reward / total_risk
    
    note(f"parcels={[(p.volume, p.take_profit) for p in parcels]} total_volume={total_volume:.2f} "
         f"weighted_risk_reward={risk_reward:.3f} (min required {min_risk_reward})")

    if risk_reward + 1e-12 < min_risk_reward:
        note("REJECTED: weighted risk:reward is below the configured minimum")
        return None

    note("ACCEPTED (Literal Basket)")
    return TradePlan(
        instrument=signal.instrument,
        direction=signal.direction,
        entry=entry,
        stop_loss=stop_loss,
        risk_reward=risk_reward,
        total_volume=total_volume,
        risk_amount=total_risk,
        final_take_profit=parcels[-1].take_profit,
        parcels=parcels,
        trail_trigger=None, # Disabled for basket strategy
        trail_stop=None,
        minimum_lot_fallback=False,
    )