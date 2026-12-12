"""
Turns a raw Telegram message (free-text, emoji-decorated) into a structured
signal dict, or None if the message doesn't look like a trade signal at all.

Designed around messages shaped like:

    🔻 XAUUSD — SELL NOW
    💰 ENTRY ZONE ➤ 3649 – 3653
    🎯 PROFIT TARGETS
    ✅ TARGET 01 — 3645
    ✅ TARGET 02 — 3641
    ✅ TARGET 03 — 3637
    ✅ TARGET 04 — 3633
    🏆 TARGET 05 — 3329
    ❌ STOP LOSS 🛑 3664

It is deliberately tolerant: punctuation/emoji/dashes between a label and its
number can vary, so we match on keywords and pull the first number(s) that
follow on the same line (or, for entry zones, two numbers separated by a dash).
"""
import re
from dataclasses import dataclass, field
from typing import List, Optional

NUMBER = r"[-+]?\d{1,6}(?:\.\d+)?"


@dataclass
class Signal:
    instrument: str
    direction: str  # "buy" or "sell"
    entry_low: float
    entry_high: float
    targets: List[float] = field(default_factory=list)
    stop_loss: float = 0.0

    @property
    def entry(self) -> float:
        """Midpoint of the entry zone, used for R:R math."""
        return (self.entry_low + self.entry_high) / 2


def _find_direction(text: str) -> Optional[str]:
    if re.search(r"\bBUY\b", text, re.IGNORECASE):
        return "buy"
    if re.search(r"\bSELL\b", text, re.IGNORECASE):
        return "sell"
    return None


def _find_instrument(text: str, signal_keyword: str) -> bool:
    # signal_keyword is the plain word channels actually write, e.g. "XAUUSD" -
    # separate from whatever suffixed symbol name the broker trades it under.
    return re.search(re.escape(signal_keyword), text, re.IGNORECASE) is not None


def _find_entry_zone(text: str):
    m = re.search(
        r"ENTRY[^0-9\-]{0,15}(" + NUMBER + r")\s*[-–—to]+\s*(" + NUMBER + r")",
        text,
        re.IGNORECASE,
    )
    if m:
        a, b = float(m.group(1)), float(m.group(2))
        return min(a, b), max(a, b)

    # Single-price entry (no zone), e.g. "ENTRY 3650"
    m = re.search(r"ENTRY[^0-9\-]{0,15}(" + NUMBER + r")", text, re.IGNORECASE)
    if m:
        price = float(m.group(1))
        return price, price

    return None, None


def _find_targets(text: str) -> List[float]:
    targets = []
    for m in re.finditer(r"TARGET\s*0?(\d+)[^\d\-]{0,10}(" + NUMBER + r")", text, re.IGNORECASE):
        idx = int(m.group(1))
        price = float(m.group(2))
        targets.append((idx, price))
    targets.sort(key=lambda t: t[0])
    return [price for _, price in targets]


def _find_stop_loss(text: str) -> Optional[float]:
    m = re.search(r"STOP\s*LOSS[^0-9\-]{0,10}(" + NUMBER + r")", text, re.IGNORECASE)
    if m:
        return float(m.group(1))
    m = re.search(r"\bSL\b[^0-9\-]{0,10}(" + NUMBER + r")", text, re.IGNORECASE)
    if m:
        return float(m.group(1))
    return None


def parse_signal(text: str, signal_keyword: str, broker_symbol: str) -> Optional[Signal]:
    """
    Returns a Signal if `text` contains enough fields to act on, else None.
    `signal_keyword` is the plain-text instrument name the channel writes
    (e.g. "XAUUSD"); messages about other instruments are ignored.
    `broker_symbol` is the exact, possibly-suffixed symbol name your broker
    trades it under (e.g. "XAUUSDm") and is what ends up on the Signal.
    """
    direction = _find_direction(text)
    matched = _find_instrument(text, signal_keyword)
    entry_low, entry_high = _find_entry_zone(text)
    stop_loss = _find_stop_loss(text)
    targets = _find_targets(text)

    if not (direction and matched and entry_low and stop_loss and targets):
        return None

    return Signal(
        instrument=broker_symbol,
        direction=direction,
        entry_low=entry_low,
        entry_high=entry_high,
        targets=targets,
        stop_loss=stop_loss,
    )
