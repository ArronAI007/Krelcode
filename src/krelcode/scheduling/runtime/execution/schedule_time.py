"""Local-time and cron helpers for the schedule scheduler."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Mapping
from zoneinfo import ZoneInfo
from krelcode.contracts.scheduling import CronDstPolicy


def _local_time(timestamp: float, timezone_name: str) -> datetime:
    zone = ZoneInfo(timezone_name or "UTC")
    return datetime.fromtimestamp(timestamp, zone)


def _local_cron_instants(
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    zone: ZoneInfo,
    policy: CronDstPolicy,
) -> tuple[tuple[datetime, float, Mapping[str, object]], ...]:
    output: list[tuple[datetime, float, Mapping[str, object]]] = []
    folds = (0, 1) if policy is CronDstPolicy.RUN_TWICE else (0,)
    for fold in folds:
        local = datetime(
            year, month, day, hour, minute, tzinfo=zone, fold=fold)
        utc = local.astimezone(timezone.utc)
        round_trip = utc.astimezone(zone)
        if (
            round_trip.year,
            round_trip.month,
            round_trip.day,
            round_trip.hour,
            round_trip.minute,
        ) != (year, month, day, hour, minute):
            continue
        if policy is CronDstPolicy.SKIP_AMBIGUOUS:
            other_fold = datetime(
                year, month, day, hour, minute,
                tzinfo=zone, fold=1 - fold).astimezone(timezone.utc)
            if other_fold != utc:
                continue
        output.append((
            local,
            utc.timestamp(),
            {"fold": fold, "dst_policy": policy.value},
        ))
    return tuple(output)


def _percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(
        len(ordered) - 1,
        max(0, int(round((len(ordered) - 1) * ratio))),
    )
    return round(ordered[index], 3)
