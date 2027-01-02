"""Small timestamp helpers shared by memory models and temporal mixin."""

from __future__ import annotations

from dataclasses import dataclass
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


DEFAULT_MEMORY_TTL_SECONDS = 30 * 24 * 60 * 60
DEFAULT_MEMORY_TTL_DOWNWEIGHT_FACTOR = 0.25


@dataclass(frozen=True)
class MemoryFreshness:
    """Freshness of one memory relative to its last verification/update."""

    reference_at: str = ""
    reference_kind: str = "missing"
    verified: bool = False
    age_seconds: float = 0.0
    age_days: float = 0.0
    ttl_seconds: float = DEFAULT_MEMORY_TTL_SECONDS
    expired: bool = False
    freshness_ratio: float = 1.0
    downweight_factor: float = 1.0

    def to_dict(self) -> dict[str, object]:
        return {
            "reference_at": self.reference_at,
            "reference_kind": self.reference_kind,
            "verified": self.verified,
            "age_seconds": round(self.age_seconds, 3),
            "age_days": round(self.age_days, 3),
            "ttl_seconds": self.ttl_seconds,
            "expired": self.expired,
            "freshness_ratio": round(self.freshness_ratio, 6),
            "downweight_factor": round(self.downweight_factor, 6),
        }


@dataclass(frozen=True)
class MemoryTTLPolicy:
    """TTL policy: unverified memory is downweighted but not erased."""

    ttl_seconds: float = DEFAULT_MEMORY_TTL_SECONDS
    downweight_factor: float = DEFAULT_MEMORY_TTL_DOWNWEIGHT_FACTOR

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "ttl_seconds", max(0.0, float(self.ttl_seconds)))
        object.__setattr__(
            self,
            "downweight_factor",
            max(0.0, min(1.0, float(self.downweight_factor))),
        )

    def freshness(
        self,
        entry: object,
        *,
        now: float | None = None,
    ) -> MemoryFreshness:
        return memory_freshness(
            entry,
            now=now,
            ttl_seconds=self.ttl_seconds,
            downweight_factor=self.downweight_factor,
        )

    def expired(self, entry: object, *, now: float | None = None) -> bool:
        return self.freshness(entry, now=now).expired


def memory_freshness(
    entry: object,
    *,
    now: float | None = None,
    ttl_seconds: float | None = None,
    downweight_factor: float | None = None,
) -> MemoryFreshness:
    """Compute age since last verification (fallback: update/creation time)."""
    ttl = (
        DEFAULT_MEMORY_TTL_SECONDS
        if ttl_seconds is None else max(0.0, float(ttl_seconds)))
    factor = (
        DEFAULT_MEMORY_TTL_DOWNWEIGHT_FACTOR
        if downweight_factor is None
        else max(0.0, min(1.0, float(downweight_factor)))
    )
    raw_reference = ""
    kind = "missing"
    verified = False
    for attr, candidate_kind in (
        ("last_verified_at", "last_verified_at"),
        ("updated_at", "updated_at"),
        ("created_at", "created_at"),
    ):
        value = str(getattr(entry, attr, "") or "").strip()
        if value:
            raw_reference = value
            kind = candidate_kind
            verified = candidate_kind == "last_verified_at"
            break
    current = float(now) if now is not None else datetime.now(
        timezone.utc).timestamp()
    timestamp = parse_memory_timestamp(raw_reference)
    if timestamp is not None and timestamp > 0:
        age = max(0.0, current - timestamp)
        has_reference = True
    else:
        age = 0.0
        has_reference = False
    expired = ttl > 0 and (not has_reference or age >= ttl)
    ratio = (
        0.0 if expired and ttl > 0
        else max(0.0, 1.0 - min(age / ttl, 1.0)) if ttl > 0
        else 1.0
    )
    return MemoryFreshness(
        reference_at=raw_reference,
        reference_kind=kind,
        verified=verified,
        age_seconds=age,
        age_days=age / 86_400.0,
        ttl_seconds=ttl,
        expired=expired,
        freshness_ratio=ratio,
        downweight_factor=factor if expired else 1.0,
    )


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
    "DEFAULT_MEMORY_TTL_DOWNWEIGHT_FACTOR",
    "DEFAULT_MEMORY_TTL_SECONDS",
    "MemoryFreshness",
    "MemoryTTLPolicy",
    "memory_freshness",
    "iso_timestamp",
    "memory_temporally_active",
    "optional_float",
    "parse_memory_timestamp",
    "string_tuple",
    "timestamp_to_iso",
]
