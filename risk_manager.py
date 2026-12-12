"""
Evaluates a signal and allocates risk-sized volume across TP1/TP2/TP3.
"""
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import List

from signal_parser import Signal


@dataclass
class SymbolConstraints:
    """Broker-specific contract and lot constraints fetched from MT5."""
    contract_size: float
    volume_min: float
    volume_max: float
    volume_step: float


@dataclass
class Parcel:
    """A tranche of the position, closed automatically at its take-profit."""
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


def _allocate_units(total_units: int, weights: List[float], minimum_units: int) -> List[int]:
    """Allocate lot-step units by weight, preserving all units and a minimum per tranche."""
    quotas = [total_units * weight / sum(weights) for weight in weights]
    units = [max(minimum_units, int(quota)) for quota in quotas]

    while sum(units) > total_units:
        candidates = [
            index for index, value in enumerate(units)
            if value > minimum_units
        ]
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


def evaluate_signal(
    signal: Signal,
    account_balance: float,
    min_risk_reward: float,
    risk_percent: float,
    constraints: SymbolConstraints,
) -> TradePlan | None:
    """
    Size total volume from account risk, then allocate 50/30/20 across TP1-3.

    Smaller valid positions use TP1 + runner at TP3, then TP1 only when they
    cannot support multiple broker-minimum tranches. The R:R gate uses the
    actual tranche volumes after lot-step rounding.
    """
    if not signal.targets or constraints.volume_step <= 0 or constraints.contract_size <= 0:
        return None

    entry = signal.entry
    stop_loss = signal.stop_loss
    risk_distance = abs(entry - stop_loss)
    if risk_distance <= 0:
        return None

    if signal.direction == "buy":
        if stop_loss >= entry or any(target <= entry for target in signal.targets[:3]):
            return None
    elif signal.direction == "sell":
        if stop_loss <= entry or any(target >= entry for target in signal.targets[:3]):
            return None
    else:
        return None

    risk_budget = account_balance * (risk_percent / 100.0)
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
    if (
        total_units < minimum_units
        or maximum_units < minimum_units
        or total_units > maximum_units
    ):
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

    trail_trigger = signal.targets[1] if len(signal.targets) > 1 else None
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
        trail_trigger=trail_trigger,
        trail_stop=signal.targets[0] if trail_trigger is not None else None,
    )
