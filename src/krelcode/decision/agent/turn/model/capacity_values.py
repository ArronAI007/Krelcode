"""Small numeric coercions shared by the harness runtime."""

from __future__ import annotations


def _active_count(manager: object | None) -> int:
    if manager is None:
        return 0
    list_jobs = getattr(manager, "list_jobs", None)
    if callable(list_jobs):
        try:
            return sum(
                1 for item in list_jobs()
                if str(getattr(item, "status", ""))
                in {"running", "queued", "pending"}
            )
        except Exception:
            return 0
    status_lines = getattr(manager, "status_lines", None)
    if callable(status_lines):
        try:
            return len(status_lines())
        except Exception:
            return 0
    return 0


def _float_value(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


def _int_value(value: object, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _ratio(value: int, limit: int) -> float:
    return min(1.0, max(0.0, value / limit)) if limit else 0.0
