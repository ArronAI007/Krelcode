"""Priority-aware trace retention with deterministic sampling and tail capture."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Optional

from ..core.durable_files import atomic_write_text
from ..core.layout import WorkspaceLayout
from .metrics import SEVERITY_RANK, SLOAlert, SLOMonitor, SLOSnapshot
from .models import EventEnvelope
from .settings import SLOAlertRoute, SLOConfig, SLONotifier


@dataclass(frozen=True)
class RetentionResult:
    events: tuple[EventEnvelope, ...] = ()
    dropped: int = 0
    buffered: bool = False
    retained: bool = False


class TraceRetentionPolicy:
    """Keep critical/high-risk/long-tail traces and sample routine traffic."""

    _CRITICAL_NAMES = frozenset({
        "run_finished",
        "run_failed",
        "run_cancelled",
        "task_state_changed",
        "approval_requested",
        "approval_resolved",
        "permission_denied",
        "security_decision_recorded",
        "side_effect_confirmation_required",
        "artifact_lifecycle_changed",
        "error_classified",
        "error_occurred",
        "acceptance_evaluated",
        "interrupt_requested",
        "interrupt_acknowledged",
        "action_interrupted",
    })
    _ERROR_NAMES = frozenset({
        "run_failed",
        "error_classified",
        "error_occurred",
        "permission_denied",
        "action_interrupted",
    })
    _DEBUG_NAMES = frozenset({
        "llm_thinking_delta",
        "tool_output_delta",
        "context_assembled",
        "context_manifest_created",
        "context_dropped",
        "context_microcompacted",
        "context_compressed",
    })

    def __init__(
        self,
        *,
        sample_rate: float = 0.05,
        debug_sample_rate: float = 0.0,
        tail_buffer_events: int = 128,
        long_tail_sequence_threshold: int = 200,
        keep_high_risk: bool = True,
    ) -> None:
        self.sample_rate = min(1.0, max(0.0, float(sample_rate)))
        self.debug_sample_rate = min(
            1.0, max(0.0, float(debug_sample_rate)))
        self.tail_buffer_events = max(1, int(tail_buffer_events))
        self.long_tail_sequence_threshold = max(
            1, int(long_tail_sequence_threshold))
        self.keep_high_risk = bool(keep_high_risk)
        self._lock = threading.RLock()
        self._retained: set[str] = set()
        self._buffers: dict[str, deque[EventEnvelope]] = {}
        self._dropped: dict[str, int] = {}

    def process(self, envelope: EventEnvelope) -> RetentionResult:
        trace_id = envelope.trace_id or envelope.run_id
        with self._lock:
            if trace_id in self._retained:
                return RetentionResult(
                    (envelope,), retained=True)
            sampled = self._sampled(trace_id, self.sample_rate)
            if envelope.name in self._DEBUG_NAMES:
                if not self._sampled(trace_id, self.debug_sample_rate):
                    self._dropped[trace_id] = (
                        self._dropped.get(trace_id, 0) + 1)
                    return RetentionResult(dropped=1)
            if sampled:
                self._retained.add(trace_id)
                return RetentionResult(
                    self._flush(trace_id, envelope),
                    retained=True,
                )
            trigger = (
                envelope.name in self._ERROR_NAMES
                or (
                    self.keep_high_risk
                    and _has_high_risk(envelope.payload)
                )
                or (
                    envelope.name == "run_finished"
                    and envelope.sequence
                    >= self.long_tail_sequence_threshold
                )
            )
            if trigger:
                self._retained.add(trace_id)
                return RetentionResult(
                    self._flush(trace_id, envelope),
                    retained=True,
                )
            if envelope.name in {"run_finished", "run_cancelled"}:
                buffered = self._buffers.pop(trace_id, ())
                dropped = len(buffered)
                if dropped:
                    self._dropped[trace_id] = (
                        self._dropped.get(trace_id, 0) + dropped)
                return RetentionResult((envelope,), dropped=dropped)
            if envelope.name in self._CRITICAL_NAMES:
                return RetentionResult((envelope,))
            buffer = self._buffers.setdefault(
                trace_id, deque(maxlen=self.tail_buffer_events))
            if len(buffer) == buffer.maxlen:
                self._dropped[trace_id] = (
                    self._dropped.get(trace_id, 0) + 1)
            buffer.append(envelope)
            return RetentionResult(buffered=True)

    def dropped_for_trace(self, trace_id: str) -> int:
        with self._lock:
            return self._dropped.get(trace_id, 0)

    def retained(self, trace_id: str) -> bool:
        with self._lock:
            return trace_id in self._retained

    def _flush(
        self,
        trace_id: str,
        trigger: EventEnvelope,
    ) -> tuple[EventEnvelope, ...]:
        buffer = self._buffers.pop(trace_id, deque())
        return (*tuple(buffer), trigger)

    @staticmethod
    def _sampled(trace_id: str, rate: float) -> bool:
        if rate <= 0:
            return False
        if rate >= 1:
            return True
        value = int(hashlib.sha256(trace_id.encode("utf-8")).hexdigest()[:8], 16)
        return value / 0xFFFFFFFF < rate


def _has_high_risk(value: object) -> bool:
    if isinstance(value, Mapping):
        risk = value.get("risk")
        if isinstance(risk, str) and risk.lower() in {"high", "critical"}:
            return True
        if isinstance(risk, Mapping):
            level = str(risk.get("level") or "").lower()
            if level in {"high", "critical"} or bool(
                risk.get("requires_approval", False)
            ):
                return True
        if bool(value.get("high_risk", False)):
            return True
        return any(_has_high_risk(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_high_risk(item) for item in value)
    return False


class SLOAlertManager:
    """Alert lifecycle, escalation routing, notifications and auto action."""

    def __init__(
        self,
        layout: WorkspaceLayout,
        config: SLOConfig,
        *,
        notifier: SLONotifier | None = None,
        incident_controller: object | None = None,
        rollback_controller: Callable[[str, str], object] | None = None,
        action_hook: Callable[[Mapping[str, object]], object] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.layout = layout
        self.config = config
        self.notifier = notifier or SLONotifier(layout, clock=clock)
        self.incident_controller = incident_controller
        self.rollback_controller = rollback_controller
        self.action_hook = action_hook
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self.last_state: dict[str, object] = {}

    def load_records(self) -> dict[str, dict[str, object]]:
        path = self.layout.slo_alert_state
        if not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        records = raw.get("records") if isinstance(raw, Mapping) else None
        if not isinstance(records, Mapping):
            return {}
        return {
            str(key): dict(value)
            for key, value in records.items()
            if isinstance(value, Mapping)
        }

    def snapshot(self) -> dict[str, object]:
        records = self.load_records()
        ordered = sorted(
            records.values(),
            key=lambda item: (
                str(item.get("status") or ""),
                float(str(item.get("last_seen_at") or 0.0)),
            ),
            reverse=True,
        )
        return {
            "records": ordered,
            "active": [
                item for item in ordered
                if str(item.get("status") or "") == "open"
            ],
            "resolved": [
                item for item in ordered
                if str(item.get("status") or "") == "resolved"
            ],
            "last_state": self.last_state,
        }

    def process(
        self,
        snapshot: SLOSnapshot,
        *,
        now: float | None = None,
    ) -> dict[str, object]:
        timestamp = float(now) if now is not None else float(self._clock())
        with self._lock:
            records = self.load_records()
            notifications: list[dict[str, object]] = []
            active_keys: set[str] = set()
            tracked: list[tuple[SLOSnapshot, SLOAlert]] = []

            def _collect_alerts(item: SLOSnapshot) -> None:
                for alert in item.alerts:
                    tracked.append((item, alert))
                for child in item.rules:
                    _collect_alerts(child)

            _collect_alerts(snapshot)
            for source, alert in tracked:
                if SEVERITY_RANK.get(alert.severity, 0) < SEVERITY_RANK[
                    self.config.track_min_severity
                ]:
                    continue
                rule_id = alert.rule_id or source.rule_id
                key = f"{rule_id}:{alert.code}:{alert.metric}"
                active_keys.add(key)
                alert_dict = alert.to_dict()
                existing = records.get(key)
                is_new = not existing or str(existing.get("status")) != "open"
                record: dict[str, object]
                if is_new:
                    record = {
                        "key": key,
                        "rule_id": rule_id,
                        "alert": alert_dict,
                        "status": "open",
                        "first_seen_at": timestamp,
                        "last_seen_at": timestamp,
                        "resolved_at": 0.0,
                        "occurrences": 1,
                        "escalation_level": 0,
                        "notifications": 0,
                        "notified_count": 0,
                        "last_notified_at": 0.0,
                        "next_escalation_at": (
                            timestamp
                            + self.config.escalation_interval_seconds),
                        "notify_error": "",
                        "action_errors": [],
                        "action_level": -1,
                    }
                    should_notify = (
                        SEVERITY_RANK.get(alert.severity, 0)
                        >= SEVERITY_RANK[self.config.notify_min_severity])
                else:
                    record = dict(existing or {})
                    record["alert"] = alert_dict
                    record["last_seen_at"] = timestamp
                    record["occurrences"] = int(
                        str(record.get("occurrences") or 0)) + 1
                    level = int(str(record.get("escalation_level") or 0))
                    due = (
                        timestamp >= float(str(
                            record.get("next_escalation_at") or 0.0))
                        and level < self.config.max_escalations
                    )
                    if due:
                        record["escalation_level"] = level + 1
                        record["next_escalation_at"] = (
                            timestamp
                            + self.config.escalation_interval_seconds
                            * (level + 2)
                        )
                    should_notify = due
                if should_notify:
                    sent = self._notify_alert(
                        alert, rule_id, record, status="open")
                    notifications.extend(sent)
                    record["notified_count"] = int(
                        str(record.get("notified_count") or 0)) + len(sent)
                    record["notifications"] = int(
                        str(record.get("notifications") or 0)) + 1
                    record["last_notified_at"] = timestamp
                raw_action_level = record.get("action_level")
                action_level = (
                    int(str(raw_action_level))
                    if raw_action_level not in (None, "") else -1
                )
                if (
                    alert.severity == "critical"
                    and self.config.incident_mode_on_critical
                    and action_level
                    < int(str(record.get("escalation_level") or 0))
                ):
                    self._apply_critical_action(
                        record, alert_dict, source, timestamp)
                records[key] = record
            resolved: list[dict[str, object]] = []
            for key, record in list(records.items()):
                if str(record.get("status")) != "open" or key in active_keys:
                    continue
                updated = dict(record)
                updated["status"] = "resolved"
                updated["resolved_at"] = timestamp
                updated["next_escalation_at"] = 0.0
                if self.config.notify_on_resolve:
                    resolved_alert = _alert_from_dict(updated.get("alert"))
                    if resolved_alert is not None:
                        notifications.extend(self._notify_alert(
                            resolved_alert,
                            str(updated.get("rule_id") or ""),
                            updated, status="resolved"))
                records[key] = updated
                resolved.append(_public_record(updated))
            atomic_write_text(
                self.layout.slo_alert_state,
                json.dumps(
                    {
                        "version": 1,
                        "updated_at": timestamp,
                        "records": records,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ) + "\n",
            )
            summary = {
                "updated_at": timestamp,
                "active": [
                    _public_record(records[key])
                    for key in sorted(active_keys) if key in records
                ],
                "resolved": resolved,
                "notifications": notifications,
                "active_count": len(active_keys),
                "resolved_count": len(resolved),
            }
            self.last_state = summary
            return summary

    def _notify_alert(
        self,
        alert: SLOAlert,
        rule_id: str,
        record: Mapping[str, object],
        *,
        status: str,
    ) -> list[dict[str, object]]:
        routes = self.config.routes or (
            SLOAlertRoute(
                route_id="local",
                min_severity=self.config.notify_min_severity,
                target="local",
            ),
        )
        results: list[dict[str, object]] = []
        for route in routes:
            if not route.matches(alert, rule_id):
                continue
            result = self.notifier.notify(route, record, status=status)
            results.append(result)
            if not bool(result.get("ok", False)) and result.get("error"):
                if isinstance(record, dict):
                    record["notify_error"] = str(result.get("error"))
        return results

    def _apply_critical_action(
        self,
        record: dict[str, object],
        alert: Mapping[str, object],
        snapshot: SLOSnapshot,
        timestamp: float,
    ) -> None:
        raw_errors = record.get("action_errors")
        errors = [
            str(item) for item in raw_errors
        ] if isinstance(raw_errors, list) else []
        mode = self.config.incident_mode_on_critical
        transition = getattr(
            self.incident_controller, "transition_incident", None)
        if mode:
            if callable(transition):
                try:
                    applied = transition(
                        mode,
                        reason=(
                            f"SLO critical alert {alert.get('code', '')} "
                            f"rule={snapshot.rule_id}"),
                    )
                    if hasattr(applied, "to_dict"):
                        record["incident_snapshot"] = applied.to_dict()
                    record["incident_mode"] = mode
                    record["incident_triggered"] = True
                except Exception as exc:
                    errors.append(
                        f"incident transition {mode}: "
                        f"{type(exc).__name__}: {exc}")
            else:
                errors.append("incident controller unavailable")
        rollback = self.rollback_controller
        if self.config.auto_rollback_on_critical and callable(rollback):
            batch_id = _batch_from_scope(alert.get("scope"))
            if not batch_id:
                batch_id = _batch_from_scope(snapshot.scope)
            if batch_id:
                try:
                    outcome = rollback(
                        batch_id,
                        f"SLO critical alert {alert.get('code', '')} "
                        f"rule={snapshot.rule_id}",
                    )
                    record["rollback_triggered"] = True
                    record["rollback_batch_id"] = batch_id
                    if hasattr(outcome, "to_dict"):
                        record["rollback_result"] = outcome.to_dict()
                    else:
                        record["rollback_result"] = {"result": str(outcome)}
                except Exception as exc:
                    errors.append(
                        f"rollback {batch_id}: "
                        f"{type(exc).__name__}: {exc}")
        hook = self.action_hook
        if callable(hook):
            try:
                hook({
                    "alert": dict(alert),
                    "rule_id": snapshot.rule_id,
                    "scope": dict(snapshot.scope),
                    "timestamp": timestamp,
                })
                record["action_hook_applied"] = True
            except Exception as exc:
                errors.append(f"action hook: {type(exc).__name__}: {exc}")
        record["action_errors"] = errors
        record["action_level"] = int(
            str(record.get("escalation_level") or 0))


class SLOBackgroundMonitor:
    """Continuous SLO evaluation with durable history and alert automation."""

    def __init__(
        self,
        workspace_root: Path,
        config: SLOConfig | None = None,
        *,
        notifier: SLONotifier | None = None,
        incident_controller: object | None = None,
        rollback_controller: Callable[[str, str], object] | None = None,
        action_hook: Callable[[Mapping[str, object]], object] | None = None,
        clock: Callable[[], float] | None = None,
        monitor: SLOMonitor | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).expanduser().resolve()
        self.layout = WorkspaceLayout.for_workspace(self.workspace_root)
        self.config = config or SLOConfig()
        self._clock = clock or time.time
        self.monitor = monitor or SLOMonitor(
            self.config.thresholds, ruleset=self.config.ruleset)
        self.notifier = notifier or SLONotifier(
            self.layout, clock=self._clock)
        self.alert_manager = SLOAlertManager(
            self.layout,
            self.config,
            notifier=self.notifier,
            incident_controller=incident_controller,
            rollback_controller=rollback_controller,
            action_hook=action_hook,
            clock=self._clock,
        )
        self._outcome_store_factory: Optional[Callable[[], object]] = None
        self.last_snapshot: SLOSnapshot | None = None
        self.last_alert_state: dict[str, object] = {}
        self.last_error = ""
        self.evaluations = 0
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())

    def evaluate_once(self, *, now: float | None = None) -> SLOSnapshot:
        timestamp = float(now) if now is not None else float(self._clock())
        with self._lock:
            try:
                from .outcomes import OutcomeStore
                store = (
                    self._outcome_store_factory()
                    if self._outcome_store_factory is not None
                    else OutcomeStore(self.workspace_root)
                )
                list_outcomes = getattr(store, "list")
                outcomes = list_outcomes(limit=10_000)
                snapshot = self.monitor.evaluate_all(
                    outcomes,
                    _load_events_by_trace(self.layout),
                    now=timestamp,
                    admitted_only=self.config.admitted_only,
                )
                alert_state = self.alert_manager.process(
                    snapshot, now=timestamp)
                self.last_snapshot = snapshot
                self.last_alert_state = alert_state
                self.last_error = ""
                self.evaluations += 1
                if self.config.history_enabled:
                    _append_bounded_jsonl(
                        self.layout.slo_history,
                        {
                            "timestamp": timestamp,
                            "healthy": snapshot.healthy,
                            "snapshot": snapshot.to_dict(),
                            "alert_state": alert_state,
                        },
                        self.config.max_history_entries,
                    )
                return snapshot
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                if self.config.history_enabled:
                    try:
                        _append_bounded_jsonl(
                            self.layout.slo_history,
                            {"timestamp": timestamp, "error": self.last_error},
                            self.config.max_history_entries,
                        )
                    except Exception:
                        pass
                raise

    def start(self) -> bool:
        if not self.config.background_enabled:
            return False
        if self.running:
            return True
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="krelcode-slo-monitor", daemon=True)
        self._thread.start()
        return True

    def _run(self) -> None:
        while not self._stop.wait(self.config.background_interval_seconds):
            try:
                self.evaluate_once()
            except Exception:
                continue

    def close(self) -> None:
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def status(self) -> dict[str, object]:
        snapshot = self.last_snapshot
        return {
            "running": self.running,
            "background_enabled": self.config.background_enabled,
            "interval_seconds": self.config.background_interval_seconds,
            "evaluations": self.evaluations,
            "last_error": self.last_error,
            "last_snapshot": snapshot.to_dict() if snapshot else None,
            "last_alert_state": self.last_alert_state,
        }


def load_slo_alert_state(layout: WorkspaceLayout) -> dict[str, object]:
    path = layout.slo_alert_state
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    records = raw.get("records") if isinstance(raw, Mapping) else None
    if not isinstance(records, Mapping):
        return {}
    ordered = sorted(
        (dict(value) for value in records.values()
         if isinstance(value, Mapping)),
        key=lambda item: float(str(item.get("last_seen_at") or 0.0)),
        reverse=True,
    )
    return {
        "updated_at": raw.get("updated_at", 0.0),
        "records": ordered,
        "active": [
            item for item in ordered
            if str(item.get("status") or "") == "open"
        ],
        "resolved": [
            item for item in ordered
            if str(item.get("status") or "") == "resolved"
        ],
    }


def _load_events_by_trace(
    layout: WorkspaceLayout,
) -> dict[str, tuple[EventEnvelope, ...]]:
    runs_root = layout.observability_runs
    if not runs_root.is_dir():
        return {}
    grouped: dict[str, list[EventEnvelope]] = {}
    for path in sorted(runs_root.glob("*/events.jsonl"))[:1_000]:
        try:
            lines = path.read_text(
                encoding="utf-8", errors="replace").splitlines()[-50_000:]
        except OSError:
            continue
        for line in lines:
            try:
                raw = json.loads(line)
                if not isinstance(raw, Mapping):
                    continue
                event = EventEnvelope.from_dict(raw)
            except (ValueError, TypeError, json.JSONDecodeError):
                continue
            if event.trace_id:
                grouped.setdefault(event.trace_id, []).append(event)
    return {
        trace_id: tuple(sorted(
            events, key=lambda item: (item.sequence, item.timestamp)))
        for trace_id, events in grouped.items()
    }


def _append_bounded_jsonl(
    path: Path,
    payload: Mapping[str, object],
    max_entries: int,
) -> None:
    limit = max(1, int(max_entries))
    lines: list[str] = []
    if path.is_file():
        try:
            lines = path.read_text(
                encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
    if len(lines) >= limit:
        kept = lines[-(limit - 1):] if limit > 1 else []
        kept.append(json.dumps(
            dict(payload), ensure_ascii=False, sort_keys=True, default=str))
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write("\n".join(kept) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            os.chmod(path, 0o600)
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
    else:
        _append_notification(path, payload)


def _append_notification(
    path: Path,
    payload: Mapping[str, object],
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    line = json.dumps(
        dict(payload), ensure_ascii=False, sort_keys=True, default=str
    ) + "\n"
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(path, 0o600)


def _alert_from_dict(raw: object) -> SLOAlert | None:
    if not isinstance(raw, Mapping):
        return None
    try:
        raw_scope = raw.get("scope")
        return SLOAlert(
            code=str(raw.get("code") or ""),
            severity=str(raw.get("severity") or "warning"),
            metric=str(raw.get("metric") or ""),
            current=float(str(raw.get("current") or 0.0)),
            threshold=float(str(raw.get("threshold") or 0.0)),
            message=str(raw.get("message") or ""),
            rule_id=str(raw.get("rule_id") or ""),
            scope=dict(raw_scope) if isinstance(raw_scope, Mapping) else {},
        )
    except (TypeError, ValueError):
        return None


def _batch_from_scope(scope: object) -> str:
    if not isinstance(scope, Mapping):
        return ""
    direct = str(scope.get("batch") or "").strip()
    if direct and "*" not in direct and "?" not in direct:
        return direct
    cohort = str(scope.get("cohort") or "")
    for part in cohort.split(":"):
        if part.startswith("batch="):
            value = part.split("=", 1)[1].strip()
            if value and value != "-" and "*" not in value:
                return value
    return ""


def _public_record(record: Mapping[str, object]) -> dict[str, object]:
    keys = {
        "key", "rule_id", "alert", "status", "first_seen_at",
        "last_seen_at", "resolved_at", "occurrences", "escalation_level",
        "notifications", "notified_count", "last_notified_at",
        "notify_error", "incident_mode", "incident_triggered",
        "incident_snapshot", "action_hook_applied", "action_errors",
        "rollback_triggered", "rollback_batch_id", "rollback_result",
    }
    return {key: value for key, value in dict(record).items() if key in keys}



__all__ = [
    "RetentionResult",
    "SLOAlertManager",
    "SLOBackgroundMonitor",
    "TraceRetentionPolicy",
    "load_slo_alert_state",
]
