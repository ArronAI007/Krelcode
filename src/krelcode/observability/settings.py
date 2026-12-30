"""Configuration for the local observability recorder and SLO automation."""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Mapping

from ..contracts.content_capture import (
    ContentCapturePolicy,
    capture_policy_from_section,
)
from ..core.layout import WorkspaceLayout
if TYPE_CHECKING:
    from .retention import TraceRetentionPolicy

from .metrics import (
    SEVERITY_RANK,
    SLOAlert,
    SLORuleSet,
    SLOThresholds,
    ruleset_from_mapping,
    thresholds_from_mapping,
)


@dataclass(frozen=True)
class ObservabilityOptions:
    enabled: bool = True
    queue_size: int = 4_096
    max_string_chars: int = 4_000
    max_collection_items: int = 100
    include_text_previews: bool = True
    capture_policy: ContentCapturePolicy = field(
        default_factory=lambda: ContentCapturePolicy.profile_defaults(
            "local-debug"))
    sample_rate: float = 1.0
    debug_sample_rate: float = 0.0
    tail_buffer_events: int = 128
    long_tail_sequence_threshold: int = 200
    keep_high_risk: bool = True

    @classmethod
    def from_args_and_config(
        cls,
        args: argparse.Namespace,
        config: Mapping[str, object],
    ) -> "ObservabilityOptions":
        section = config.get("observability")
        raw = section if isinstance(section, Mapping) else {}
        explicit = getattr(args, "observability", None)
        enabled = bool(raw.get("enabled", True)) if explicit is None else bool(explicit)
        legacy_previews = (
            None if "include_text_previews" not in raw
            else bool(raw.get("include_text_previews"))
        )
        return cls(
            enabled=enabled,
            queue_size=_bounded_int(raw.get("queue_size"), 4_096, 64, 65_536),
            max_string_chars=_bounded_int(
                raw.get("max_string_chars"), 4_000, 128, 100_000),
            max_collection_items=_bounded_int(
                raw.get("max_collection_items"), 100, 1, 1_000),
            include_text_previews=bool(
                raw.get("include_text_previews", True)),
            capture_policy=capture_policy_from_section(
                raw,
                default_profile="local-debug",
                legacy_enabled=legacy_previews,
            ),
            sample_rate=_bounded_float(
                raw.get("sample_rate"), 1.0, 0.0, 1.0),
            debug_sample_rate=_bounded_float(
                raw.get("debug_sample_rate"), 0.0, 0.0, 1.0),
            tail_buffer_events=_bounded_int(
                raw.get("tail_buffer_events"), 128, 1, 4_096),
            long_tail_sequence_threshold=_bounded_int(
                raw.get("long_tail_sequence_threshold"),
                200,
                1,
                1_000_000,
            ),
            keep_high_risk=bool(raw.get("keep_high_risk", True)),
        )

    def retention_policy(self) -> "TraceRetentionPolicy":
        from .retention import TraceRetentionPolicy

        return TraceRetentionPolicy(
            sample_rate=self.sample_rate,
            debug_sample_rate=self.debug_sample_rate,
            tail_buffer_events=self.tail_buffer_events,
            long_tail_sequence_threshold=self.long_tail_sequence_threshold,
            keep_high_risk=self.keep_high_risk,
        )


@dataclass(frozen=True)
class SLOAlertRoute:
    route_id: str = "local"
    min_severity: str = "error"
    rule_ids: tuple[str, ...] = ()
    target: str = "local"
    url: str = ""
    timeout_seconds: float = 5.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "route_id", str(self.route_id or "local").strip())
        severity = str(self.min_severity or "error").strip().lower()
        if severity not in SEVERITY_RANK:
            severity = "error"
        object.__setattr__(self, "min_severity", severity)
        object.__setattr__(
            self,
            "rule_ids",
            tuple(
                str(item).strip()
                for item in self.rule_ids
                if str(item).strip()
            ),
        )
        target = str(self.target or "local").strip().lower()
        if target not in {"local", "webhook"}:
            target = "local"
        object.__setattr__(self, "target", target)
        object.__setattr__(self, "url", str(self.url or "").strip())
        object.__setattr__(
            self, "timeout_seconds",
            max(0.1, float(self.timeout_seconds or 5.0)))

    def matches(self, alert: SLOAlert, rule_id: str) -> bool:
        if SEVERITY_RANK.get(alert.severity, 0) < SEVERITY_RANK[
            self.min_severity
        ]:
            return False
        return not self.rule_ids or rule_id in self.rule_ids

    def to_dict(self) -> dict[str, object]:
        return {
            "route_id": self.route_id,
            "min_severity": self.min_severity,
            "rule_ids": list(self.rule_ids),
            "target": self.target,
            "url": self.url,
            "timeout_seconds": self.timeout_seconds,
        }


@dataclass(frozen=True)
class SLOConfig:
    thresholds: SLOThresholds = field(default_factory=SLOThresholds)
    ruleset: SLORuleSet = field(default_factory=SLORuleSet)
    background_enabled: bool = False
    background_interval_seconds: float = 60.0
    history_enabled: bool = True
    max_history_entries: int = 5_000
    track_min_severity: str = "warning"
    notify_min_severity: str = "error"
    max_escalations: int = 3
    escalation_interval_seconds: float = 3_600.0
    notify_on_resolve: bool = True
    routes: tuple[SLOAlertRoute, ...] = ()
    incident_mode_on_critical: str = "degraded"
    auto_rollback_on_critical: bool = True
    admitted_only: bool = False

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "SLOConfig":
        section = raw if isinstance(raw, Mapping) else {}
        thresholds = thresholds_from_mapping(section)
        ruleset = ruleset_from_mapping(section, defaults=thresholds)
        notify_min = _severity(section.get("notify_min_severity"), "error")
        return cls(
            thresholds=thresholds,
            ruleset=ruleset,
            background_enabled=_bool(
                section.get("background_enabled"), False),
            background_interval_seconds=_bounded_float(
                section.get("background_interval_seconds"),
                60.0, 0.01, 86_400.0),
            history_enabled=_bool(section.get("history_enabled"), True),
            max_history_entries=_bounded_int(
                section.get("max_history_entries"), 5_000, 1, 100_000),
            track_min_severity=_severity(
                section.get("track_min_severity"), "warning"),
            notify_min_severity=notify_min,
            max_escalations=_bounded_int(
                section.get("max_escalations"), 3, 0, 100),
            escalation_interval_seconds=_bounded_float(
                section.get("escalation_interval_seconds"),
                3_600.0, 0.01, 86_400.0),
            notify_on_resolve=_bool(
                section.get("notify_on_resolve"), True),
            routes=_routes_from_mapping(section.get("routes"), notify_min),
            incident_mode_on_critical=str(
                section.get("incident_mode_on_critical", "degraded") or ""
            ).strip(),
            auto_rollback_on_critical=_bool(
                section.get("auto_rollback_on_critical"), True),
            admitted_only=_bool(section.get("admitted_only"), False),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "thresholds": self.thresholds.__dict__.copy(),
            "ruleset": self.ruleset.to_dict(),
            "background_enabled": self.background_enabled,
            "background_interval_seconds": self.background_interval_seconds,
            "history_enabled": self.history_enabled,
            "max_history_entries": self.max_history_entries,
            "track_min_severity": self.track_min_severity,
            "notify_min_severity": self.notify_min_severity,
            "max_escalations": self.max_escalations,
            "escalation_interval_seconds": self.escalation_interval_seconds,
            "notify_on_resolve": self.notify_on_resolve,
            "routes": [route.to_dict() for route in self.routes],
            "incident_mode_on_critical": self.incident_mode_on_critical,
            "auto_rollback_on_critical": self.auto_rollback_on_critical,
            "admitted_only": self.admitted_only,
        }


class SLONotifier:
    """Durable local notification log + optional webhook fan-out."""

    def __init__(
        self,
        layout: WorkspaceLayout,
        *,
        transport: Callable[
            [str, Mapping[str, object], float], tuple[bool, str]
        ] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.layout = layout
        self.transport = transport
        self._clock = clock or time.time
        self._lock = threading.RLock()

    def notify(
        self,
        route: SLOAlertRoute,
        record: Mapping[str, object],
        *,
        status: str = "open",
    ) -> dict[str, object]:
        raw_alert = record.get("alert")
        alert = dict(raw_alert) if isinstance(raw_alert, Mapping) else {}
        payload: dict[str, object] = {
            "timestamp": float(self._clock()),
            "status": status,
            "route_id": route.route_id,
            "target": route.target,
            "rule_id": str(record.get("rule_id") or ""),
            "alert": alert,
            "first_seen_at": record.get("first_seen_at", 0.0),
            "last_seen_at": record.get("last_seen_at", 0.0),
            "occurrences": record.get("occurrences", 0),
            "escalation_level": record.get("escalation_level", 0),
        }
        ok = True
        error = ""
        if route.target == "webhook":
            if not route.url:
                ok, error = False, "webhook 缺少 url"
            else:
                try:
                    sender = self.transport or _post_json
                    ok, error = sender(
                        route.url, payload, route.timeout_seconds)
                except Exception as exc:
                    ok, error = False, f"{type(exc).__name__}: {exc}"
        event = {**payload, "ok": bool(ok), "error": str(error)}
        _append_jsonl(self.layout.slo_notifications, event)
        return event


def _post_json(
    url: str,
    payload: Mapping[str, object],
    timeout_seconds: float,
) -> tuple[bool, str]:
    try:
        body = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, default=str
        ).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "krelcode-slo-notifier",
            },
            method="POST",
        )
        with urllib.request.urlopen(
            request, timeout=max(0.1, float(timeout_seconds)),
        ) as response:
            status = int(getattr(response, "status", 200))
            if 200 <= status < 300:
                return True, ""
            return False, f"HTTP {status}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _append_jsonl(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(
        dict(payload), ensure_ascii=False, sort_keys=True, default=str
    ) + "\n"
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(path, 0o600)
    except Exception:
        pass


def _routes_from_mapping(
    raw: object,
    default_min_severity: str,
) -> tuple[SLOAlertRoute, ...]:
    items: list[object]
    if isinstance(raw, Mapping):
        items = [
            {"route_id": str(key), **dict(value)}
            for key, value in raw.items()
            if isinstance(value, Mapping)
        ]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        items = []
    routes: list[SLOAlertRoute] = []
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            continue
        raw_rules = item.get("rule_ids") or item.get("rules") or ()
        if isinstance(raw_rules, str):
            rule_ids: tuple[str, ...] = (raw_rules,)
        elif isinstance(raw_rules, (list, tuple)):
            rule_ids = tuple(str(value) for value in raw_rules)
        else:
            rule_ids = ()
        routes.append(SLOAlertRoute(
            route_id=str(
                item.get("route_id") or f"route-{index + 1}"),
            min_severity=str(
                item.get("min_severity") or default_min_severity),
            rule_ids=rule_ids,
            target=str(item.get("target") or "local"),
            url=str(item.get("url") or ""),
            timeout_seconds=_bounded_float(
                item.get("timeout_seconds"), 5.0, 0.1, 300.0),
        ))
    if routes:
        return tuple(routes)
    return (
        SLOAlertRoute(
            route_id="local",
            min_severity=default_min_severity,
            target="local",
        ),
    )


def _severity(value: object, default: str) -> str:
    text = str(value or default).strip().lower()
    return text if text in SEVERITY_RANK else default


def _bool(value: object, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return bool(value)


def _bounded_int(
    value: object, default: int, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, min(parsed, maximum))


def _bounded_float(
    value: object,
    default: float,
    minimum: float,
    maximum: float,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, min(parsed, maximum))


__all__ = [
    "ObservabilityOptions",
    "SLOAlertRoute",
    "SLOConfig",
    "SLONotifier",
]
