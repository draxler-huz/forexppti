"""
Evaluates signals and allocates risk-sized volume across TP1/TP2/TP3.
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


def _allocate_units(total_units: int, weights: List[float], minimum_units: int) -> List[int]:
    quotas = [total_units * weight / sum(weights) for weight in weights]
    units = [max(minimum_units, int(quota)) for quota in quotas]

    while sum(units) > total_units:
        candidates = [i for i, value in enumerate(units) if value > minimum_units]
        if not candidates:
            return []
        index = max(candidates, key=lambda i: units[i] - quotas[i])
        units[index] -= 1

    while sum(units) < total_units:
        index = max(range(len(units)), key=lambda i: quotas[i] - units[i])
        units[index] += 1

    return units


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
) -> TradePlan | None:
    if not signal.targets or constraints.volume_step <= 0 or constraints.contract_size <= 0:
        return None

    entry = execution_entry if execution_entry is not None else signal.entry
    stop_loss = signal.stop_loss
    risk_distance = abs(entry - stop_loss)
    if risk_distance <= 0 or risk_distance > max_stop_distance:
        return None

    if signal.direction == "buy":
        if stop_loss >= entry or any(target <= entry for target in signal.targets[:3]):
            return None
    elif signal.direction == "sell":
        if stop_loss <= entry or any(target >= entry for target in signal.targets[:3]):
            return None
    else:
        return None

    effective_risk_percent = min(risk_percent, MAX_RISK_PERCENT)
    risk_budget = account_balance * (effective_risk_percent / 100.0)
    total_volume_raw = risk_budget / (constraints.contract_size * risk_distance)
    step = Decimal(str(constraints.volume_step))
    minimum_units = max(
        1,
        _volume_units(constraints.volume_min, constraints.volume_step, ROUND_CEILING),
    )
    maximum_units = _volume_units(
        constraints.volume_max, constraints.volume_step, ROUND_FLOOR
    )
    total_units = _volume_units(total_volume_raw, constraints.volume_step, ROUND_FLOOR)
    minimum_lot_fallback = total_units < minimum_units
    if maximum_units < minimum_units or total_units > maximum_units:
        return None
    if minimum_lot_fallback:
        minimum_volume = float(step * minimum_units)
        minimum_lot_risk = minimum_volume * constraints.contract_size * risk_distance
        max_allowed_risk = account_balance * (MAX_RISK_PERCENT / 100.0)
        if minimum_lot_risk > max_allowed_risk + 1e-12:
            return None
        total_units = minimum_units

    if total_units <= 0:
        return None

    if total_units >= minimum_units * 3 and len(signal.targets) >= 3:
        target_indices = [0, 1, 2]
        weights = [0.50, 0.30, 0.20]
    elif total_units >= minimum_units * 2 and len(signal.targets) >= 2:
        target_indices = [0, min(2, len(signal.targets) - 1)]
        weights = [0.50, 0.50]
    else:
        target_indices = [0]
        weights = [1.0]

    tranche_units = _allocate_units(total_units, weights, minimum_units)
    if not tranche_units or any(units > maximum_units for units in tranche_units):
        return None

    parcels = [
        Parcel(
            volume=float(step * units),
            take_profit=signal.targets[target_index],
        )
        for target_index, units in zip(target_indices, tranche_units)
    ]
    total_volume = sum(parcel.volume for parcel in parcels)
    weighted_reward = sum(
        parcel.volume * abs(parcel.take_profit - entry) for parcel in parcels
    )
    risk_reward = weighted_reward / (total_volume * risk_distance)
    if risk_reward + 1e-12 < min_risk_reward:
        return None

    return TradePlan(
        instrument=signal.instrument,
        direction=signal.direction,
        entry=entry,
        stop_loss=stop_loss,
        risk_reward=risk_reward,
        total_volume=total_volume,
        risk_amount=total_volume * constraints.contract_size * risk_distance,
        final_take_profit=parcels[-1].take_profit,
        parcels=parcels,
        trail_trigger=signal.targets[1] if len(signal.targets) > 1 else None,
        trail_stop=signal.targets[0] if len(signal.targets) > 1 else None,
        minimum_lot_fallback=minimum_lot_fallback,
    )
