"""Small timestamp helpers shared by memory models and temporal mixin."""

from __future__ import annotations

from datetime import datetime, timezone


def optional_float(value: object) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def string_tuple(value: object) -> tuple[str, ...]:
    values: tuple[object, ...]
    if isinstance(value, str):
        values = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = tuple(value)
    else:
        values = ()
    return tuple(
        text for item in values
        if (text := str(item).strip())
    )


def iso_timestamp(value: str) -> float:
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return 0.0


def parse_memory_timestamp(value: object) -> float | None:
    """Parse ISO-8601 text or an epoch number into a UNIX timestamp."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def timestamp_to_iso(value: object | None = None) -> str:
    if value is None:
        return datetime.now(timezone.utc).astimezone().isoformat(
            timespec="seconds")
    seconds = parse_memory_timestamp(value)
    if seconds is None:
        raise ValueError(f"无效的时间戳: {value!r}")
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(
        timespec="seconds")


def memory_temporally_active(
    entry: object,
    *,
    at: float | None = None,
) -> bool:
    """Return whether a fact is valid at ``at`` (default: now)."""
    metadata = getattr(entry, "metadata", None)
    values = metadata if isinstance(metadata, dict) else {}
    valid_from = str(getattr(entry, "valid_from", "") or
                     values.get("valid_from") or "").strip()
    valid_to = str(getattr(entry, "valid_to", "") or
                   values.get("valid_to") or "").strip()
    current = at if at is not None else datetime.now(
        timezone.utc).timestamp()
    start = parse_memory_timestamp(valid_from)
    if start is not None and current < start:
        return False
    end = parse_memory_timestamp(valid_to)
    if end is not None and current >= end:
        return False
    return True


__all__ = [
    "iso_timestamp",
    "memory_temporally_active",
    "optional_float",
    "parse_memory_timestamp",
    "string_tuple",
    "timestamp_to_iso",
]
