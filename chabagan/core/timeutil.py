"""Time helpers: store UTC, display BST (UTC+6). Standard library only."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

UTC = timezone.utc
_DURATION = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhd])$")
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_ts(value: str | None) -> datetime | None:
    """Parse an offset-aware ISO 8601 timestamp and normalise it to UTC."""
    if value is None:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError(f"timestamp without UTC offset is ambiguous: {value!r}")
    return dt.astimezone(UTC)


def to_iso(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).isoformat() if dt else None


def to_display(dt: datetime | None, offset_hours: float = 6) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone(timedelta(hours=offset_hours))).isoformat()


def duration_seconds(text: str) -> float:
    """'5m' -> 300, '1h' -> 3600, '3d' -> 259200."""
    m = _DURATION.match(str(text).strip())
    if not m:
        raise ValueError(f"bad duration {text!r}; use e.g. 5m, 1h, 3d")
    return float(m.group(1)) * _UNITS[m.group(2)]


def humanize_seconds(seconds: float) -> str:
    seconds = abs(seconds)
    if seconds < 90:
        return f"{seconds:.0f} s"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    if seconds < 172800:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.1f} days"
