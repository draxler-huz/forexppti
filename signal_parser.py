"""
Turns a Telegram channel message into a structured trade signal, or None for
chatter and TP-hit/result updates.

The channel format is based on:

    📉XAUUSD 🟥 NOW
    ➡️SELL | ENTRY 3575
    ➡️TP¹ 3572
    ➡️TP² 3569
    ❌SL  3581

It also tolerates ASCII TP labels, entry zones, and STOP LOSS labels.
"""
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from typing import List, Optional

NUMBER = r"\d{1,6}(?:\.\d+)?"
_SUPERSCRIPT_MAP = str.maketrans("¹²³⁴⁵⁶⁷⁸⁹⁰", "1234567890")
_SL_TYPO_THRESHOLD = 25.0
_ASSUMED_SL_DISTANCE = 6.0
log = logging.getLogger(__name__)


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


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).translate(_SUPERSCRIPT_MAP)


def _is_update(text: str) -> bool:
    """Reject TP-hit and completed-result messages before signal parsing."""
    if parse_cancellation(text):
        return True
    normalized = _normalize(text).upper()
    if re.search(r"\bTP\s*\d?\s*HIT\b", normalized):
        return True
    if "ALL" in normalized and "TP" in normalized and "HIT" in normalized:
        return True
    return False


def parse_tp_update(text: str) -> Optional[int]:
    """Return the reported TP number, or 99 for an all-targets update."""
    if not text:
        return None

    normalized = _normalize(text).upper()
    if re.search(r"\bALL\s+TPS?\s+HITS?\b", normalized):
        return 99

    match = re.search(r"\bTP\s*(\d+)\s*HIT\b", normalized)
    return int(match.group(1)) if match else None


def parse_cancellation(text: str) -> bool:
    """Return whether a message explicitly indicates a signal cancellation."""
    if not text:
        return False

    normalized = _normalize(text).upper()
    phrases = (
        r"\bCANCEL(?:LED|ED)?\b",
        r"\bIGNORE\s+THIS\b",
        r"\bSKIP\s+THIS\b",
        r"\bINVALID\s+SETUP\b",
        r"\bCLOSE\s+MANUALLY\b",
        r"\bCLOSE\s+NOW\b",
        r"\bABORT\b",
    )
    return any(re.search(phrase, normalized) for phrase in phrases)


def _find_direction(text: str) -> Optional[str]:
    match = re.search(r"\b(BUY|SELL)\s*\|", text, re.IGNORECASE)
    if match:
        return match.group(1).lower()

    match = re.search(r"\b(BUY|SELL)\b", text, re.IGNORECASE)
    return match.group(1).lower() if match else None


def _find_instrument(text: str, signal_keyword: str) -> bool:
    # signal_keyword is the plain word channels actually write, e.g. "XAUUSD" -
    # separate from whatever suffixed symbol name the broker trades it under.
    return re.search(re.escape(signal_keyword), text, re.IGNORECASE) is not None


def _find_entry_zone(text: str):
    m = re.search(
        r"\bENTRY\b\s*(" + NUMBER + r")\s*[-–—]\s*(" + NUMBER + r")",
        text,
        re.IGNORECASE,
    )
    if m:
        a, b = float(m.group(1)), float(m.group(2))
        return min(a, b), max(a, b)

    m = re.search(r"\bENTRY\b\s*(" + NUMBER + r")", text, re.IGNORECASE)
    if m:
        price = float(m.group(1))
        return price, price

    return None, None


def _find_targets(text: str) -> List[float]:
    normalized = _normalize(text)
    targets = []
    for match in re.finditer(
        r"\bTP\s*(\d+)\s*[:\-–—]?\s*(" + NUMBER + r")",
        normalized,
        re.IGNORECASE,
    ):
        targets.append((int(match.group(1)), float(match.group(2))))
    targets.sort(key=lambda target: target[0])
    return [price for _, price in targets]


def _find_stop_loss(text: str) -> Optional[float]:
    m = re.search(r"\bSL\b\s*[:\-–—]?\s*(" + NUMBER + r")", text, re.IGNORECASE)
    if m:
        return float(m.group(1))
    m = re.search(
        r"\bSTOP\s*LOSS\b\s*[:\-–—]?\s*(" + NUMBER + r")",
        text,
        re.IGNORECASE,
    )
    return float(m.group(1)) if m else None


def _validate(
    direction: str,
    entry_low: float,
    entry_high: float,
    stop_loss: float,
    targets: List[float],
) -> bool:
    entry = (entry_low + entry_high) / 2
    if direction == "sell":
        if stop_loss <= entry:
            return False
        if any(target >= entry for target in targets):
            return False
    else:
        if stop_loss >= entry:
            return False
        if any(target <= entry for target in targets):
            return False
    return True


def parse_signal(text: str, signal_keyword: str, broker_symbol: str) -> Optional[Signal]:
    if not text or _is_update(text):
        return None
    if not _find_instrument(text, signal_keyword):
        return None

    direction = _find_direction(text)
    entry_low, entry_high = _find_entry_zone(text)
    stop_loss = _find_stop_loss(text)
    targets = _find_targets(text)

    if not (
        direction
        and entry_low is not None
        and stop_loss is not None
        and targets
    ):
        return None

    entry_mid = (entry_low + entry_high) / 2
    wrong_side_sl = (
        direction == "sell" and stop_loss <= entry_mid
    ) or (
        direction == "buy" and stop_loss >= entry_mid
    )
    if wrong_side_sl:
        return None

    original_stop_loss = stop_loss
    if abs(entry_mid - stop_loss) > _SL_TYPO_THRESHOLD:
        stop_loss = (
            entry_mid + _ASSUMED_SL_DISTANCE
            if direction == "sell"
            else entry_mid - _ASSUMED_SL_DISTANCE
        )
        log.warning(
            "Signal stop loss %.3f is more than %.1f points from entry %.3f; "
            "correcting to assumed %.1f-point stop %.3f",
            original_stop_loss,
            _SL_TYPO_THRESHOLD,
            entry_mid,
            _ASSUMED_SL_DISTANCE,
            stop_loss,
        )

    if not _validate(direction, entry_low, entry_high, stop_loss, targets):
        return None

    return Signal(
        instrument=broker_symbol,
        direction=direction,
        entry_low=entry_low,
        entry_high=entry_high,
        targets=targets,
        stop_loss=stop_loss,
    )
