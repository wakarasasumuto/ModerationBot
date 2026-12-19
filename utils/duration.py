"""Human-readable duration parsing/formatting (``30s``, ``5m``, ``1d12h`` ...)."""
from __future__ import annotations

import re

from core.errors import ModerationError

_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_FULL = re.compile(r"(?:\d{1,9}\s*[smhdw]\s*)+")
_PART = re.compile(r"(\d{1,9})\s*([smhdw])")
_MAX_SECONDS = 10 * 365 * 86400
PERMANENT_WORDS = frozenset({"perm", "permanent", "permanently", "forever", "indefinite"})


def is_permanent(text: str) -> bool:
    return text.strip().lower() in PERMANENT_WORDS


def parse_duration(text: str, *, allow_zero: bool = False) -> int:
    """Return the number of seconds described by ``text``.

    Accepts one or more ``<number><unit>`` groups with units s, m, h, d, w.
    """
    cleaned = text.strip().lower()
    if not _FULL.fullmatch(cleaned):
        raise ModerationError(
            f"I couldn't understand the duration {text[:40]!r}. Use values like `30s`, `5m`, `2h`, `1d` or `1d12h`."
        )
    total = sum(int(n) * _UNITS[u] for n, u in _PART.findall(cleaned))
    if total == 0 and not allow_zero:
        raise ModerationError("The duration must be greater than zero.")
    if total > _MAX_SECONDS:
        raise ModerationError("That duration is unreasonably long.")
    return total


def format_duration(seconds: int) -> str:
    """``93784`` -> ``1 day, 2 hours, 3 minutes, 4 seconds``."""
    parts: list[str] = []
    remaining = max(0, int(seconds))
    for name, size in (("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1)):
        qty, remaining = divmod(remaining, size)
        if qty:
            parts.append(f"{qty} {name}{'' if qty == 1 else 's'}")
    return ", ".join(parts) or "0 seconds"
