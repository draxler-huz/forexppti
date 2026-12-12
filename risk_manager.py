"""
Decides whether a parsed Signal is worth trading, and how to split the
position (in lots) across multiple take-profit targets, based on account
balance, the symbol's real contract size/volume constraints, and configured
risk settings.
"""
import math
from dataclasses import dataclass, field
from typing import List

from signal_parser import Signal


@dataclass
class SymbolConstraints:
    """The broker-specific facts needed to size a position correctly.
    Fetched from MT5 in mt5_client.py; defined here (rather than there) so
    this module has no dependency on the Windows-only MetaTrader5 package."""
    contract_size: float  # e.g. how many troy ounces one lot of XAUUSDm represents
    volume_min: float
    volume_max: float
    volume_step: float


@dataclass
class Parcel:
    """One slice of the overall position, exiting at its own take-profit."""
    volume: float  # lots, always positive - direction is carried on TradePlan
    take_profit: float


@dataclass
class TradePlan:
    instrument: str
    direction: str  # "buy" or "sell"
    entry: float
    stop_loss: float
    risk_reward: float  # weighted average across all parcels
    total_volume: float
    risk_amount: float
    parcels: List[Parcel] = field(default_factory=list)


def _round_down_to_step(value: float, step: float) -> float:
    if step <= 0:
        return value
    return math.floor(value / step) * step


def _split_volume(total_volume: float, n: int, constraints: SymbolConstraints) -> List[float]:
    """Split total_volume into n parts, each rounded down to a valid lot
    step and at least volume_min, dropping any part that doesn't meet
    volume_min."""
    raw_part = total_volume / n
    part = _round_down_to_step(raw_part, constraints.volume_step)
    part = min(part, constraints.volume_max)
    if part < constraints.volume_min:
        return []
    return [part] * n


def evaluate_signal(
    signal: Signal,
    account_balance: float,
    min_risk_reward: float,
    risk_percent: float,
    num_targets_to_use: int,
    constraints: SymbolConstraints,
) -> TradePlan | None:
    """
    Returns a TradePlan if the signal clears the minimum R:R bar and the
    position sizes out to at least one valid lot-step parcel, else None.

    The position is split evenly across the nearest `num_targets_to_use`
    targets in the message (1 = only the first/nearest target, no scaling
    out; 2+ = partial take-profits). All parcels share the same entry and
    stop loss, so total dollar risk is unchanged by how many targets are
    used - only how the reward is realised changes.
    """
    n = max(1, min(num_targets_to_use, len(signal.targets)))
    targets_used = signal.targets[:n]

    entry = signal.entry
    stop_loss = signal.stop_loss

    risk_distance = abs(entry - stop_loss)
    if risk_distance <= 0:
        return None

    # Sanity check: for a BUY, stop must be below entry and all targets above;
    # for SELL, reverse. A target on the wrong side of entry is a malformed
    # signal and the whole trade is rejected rather than silently dropping it.
    if signal.direction == "buy":
        if not (stop_loss < entry) or any(t <= entry for t in targets_used):
            return None
    else:
        if not (entry < stop_loss) or any(t >= entry for t in targets_used):
            return None

    # Equal-weighted average reward across the parcels we'll actually take.
    reward_distances = [abs(t - entry) for t in targets_used]
    avg_reward_distance = sum(reward_distances) / len(reward_distances)
    risk_reward = avg_reward_distance / risk_distance
    if risk_reward < min_risk_reward:
        return None

    risk_amount = account_balance * (risk_percent / 100.0)
    # $ risk = volume_lots * contract_size * risk_distance (price units).
    # contract_size comes straight from the broker's own symbol info, so this
    # is correct whatever Exness's lot size for this symbol actually is.
    total_volume_raw = risk_amount / (constraints.contract_size * risk_distance)

    volume_parts = _split_volume(total_volume_raw, n, constraints)
    if not volume_parts:
        return None

    parcels = [Parcel(volume=v, take_profit=tp) for v, tp in zip(volume_parts, targets_used)]
    total_volume = sum(p.volume for p in parcels)

    return TradePlan(
        instrument=signal.instrument,
        direction=signal.direction,
        entry=entry,
        stop_loss=stop_loss,
        risk_reward=risk_reward,
        total_volume=total_volume,
        risk_amount=risk_amount,
        parcels=parcels,
    )
