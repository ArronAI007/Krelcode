"""Small AG-UI Gateway parsing and cursor helpers."""

from __future__ import annotations

import ipaddress
import re

from krelcode.contracts.channel import ChannelBinding


def binding_cursor(binding: ChannelBinding) -> int:
    text = str(binding.event_cursor or "").strip()
    if not text:
        return 0
    try:
        return max(0, int(text.rsplit(":", 1)[-1]))
    except ValueError:
        return 0


def is_loopback(host: str) -> bool:
    normalized = str(host or "").strip().lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def safe_surface_id(value: object) -> str:
    normalized = re.sub(
        r"[^A-Za-z0-9_-]+", "-", str(value or "")).strip("-")
    return normalized[:80] or "surface"


def int_value(value: object, default: int = 0) -> int:
    try:
        return int(str(value)) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


def float_value(value: object, default: float) -> float:
    try:
        return float(str(value)) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


__all__ = [
    "binding_cursor",
    "float_value",
    "int_value",
    "is_loopback",
    "safe_surface_id",
]
