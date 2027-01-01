"""Read-only workspace store behind the Web UI API."""
from __future__ import annotations
from krelcode.core.layout import WorkspaceLayout
import json
import math
import os
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional
from krelcode.contracts.application import ApplicationRequest, ApplicationRequestFactory
from krelcode.contracts.agent import AgentContract
from krelcode.contracts.agent_semantics import AgentSemanticTrace
from krelcode.contracts.execution_health import (
    UsageProjection,
    VisibleOutputObservation,
    build_agent_reliability_report,
)
from krelcode.contracts.runtime_release import RuntimeReleaseManifest
from krelcode.observability.journal import (
    filter_log_records,
    read_log_records,
)
from krelcode.observability.models import (
    EventEnvelope,
    RunManifest,
    log_records_from_event,
)
from krelcode.observability.health_stats import build_span_health_report
from krelcode.observability.semantic_trace import build_semantic_trace
from .event_filters import business_flow_report, memory_operations_report, trace_diff_report
from krelcode.observability.execution_health import (
    build_execution_health,
    build_session_usage,
)
from krelcode.observability.tool_diagnostics import (
    build_loop_depth_report,
    build_tool_execution_diagnosis,
)
from krelcode.observability.metrics import (
    SLOMonitor,
    SLOThresholds,
)
from krelcode.observability.retention import load_slo_alert_state
from krelcode.observability.settings import SLOConfig, TokenBudgetConfig
from krelcode.observability.cost_governance import (
    build_token_budget_report,
    token_usage_records_from_events,
)
from krelcode.observability.outcomes import (
    OutcomeEvaluator,
    OutcomeStore,
    build_error_rate_report,
)
from krelcode.observability.projection import build_retry_rate_report
from krelcode.contracts.cost_governance import TokenUsageRecord
from krelcode.contracts.observability_metrics import LogRecord
from krelcode.contracts.outcome import BusinessOutcome
from krelcode.contracts.audit import AuditEntityQuery
class AuditRecordReaderPort:
    """Read-only audit evidence source injected by composition.

    ``webui`` never resolves the local audit archive itself; the process
    host injects a reader so a Web-UI capability cannot widen the Web UI's
    dependency surface.
    """

    def query(
        self,
        query: AuditEntityQuery,
    ) -> tuple[Mapping[str, object], ...]:  # pragma: no cover - protocol
        raise NotImplementedError

_SAFE_ID_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")


def safe_run_id(value: str) -> str:
    text = str(value or "").strip()
    if not text or any(char not in _SAFE_ID_CHARS for char in text):
        raise ValueError("非法 run id")
    return text
#: 没有事件时，"还在启动"与"进程已经没了"的分界（秒）。
IDLE_GRACE_SECONDS = 300.0
class DashboardStore:
    def __init__(
        self,
        workspace_root: Path,
        *,
        slo_thresholds: SLOThresholds | None = None,
        slo_config: SLOConfig | None = None,
        token_budget_config: TokenBudgetConfig | None = None,
        audit_path: Path | None = None,
        audit_reader: AuditRecordReaderPort | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).expanduser().resolve()
        self.layout = WorkspaceLayout.for_workspace(self.workspace_root)
        self.runs_root = self.layout.observability_runs
        self.profile_path = self.layout.active_experiment
        self.channel_bindings_path = self.layout.channel_bindings
        self.outcome_store = OutcomeStore(self.workspace_root)
        self.audit_path = (
            Path(audit_path)
            if audit_path is not None
            else self.layout.audit_log
        )
        self.audit_reader = audit_reader
        self.outcome_evaluator = OutcomeEvaluator()
        resolved_config = slo_config or SLOConfig()
        if (
            slo_thresholds is not None
            and slo_thresholds != resolved_config.thresholds
        ):
            resolved_config = replace(
                resolved_config, thresholds=slo_thresholds)
        self.slo_config = resolved_config
        self.slo_monitor = SLOMonitor(
            resolved_config.thresholds,
            ruleset=resolved_config.ruleset,
        )
        self.token_budget_config = (
            token_budget_config or TokenBudgetConfig())
        self._visible_output_lock = threading.Lock()
    def list_runs(self, *, limit: int = 200) -> list[dict[str, object]]:
        if not self.runs_root.is_dir():
            return []
        manifests: list[RunManifest] = []
        for path in self.runs_root.glob("*/manifest.json"):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(raw, Mapping):
                    continue
                manifests.append(RunManifest.from_dict(raw))
            except (OSError, ValueError, json.JSONDecodeError):
                continue
        manifests.sort(key=lambda item: item.started_at, reverse=True)
        return [
            self._run_summary(manifest)
            for manifest in manifests[:max(1, min(int(limit), 1_000))]
        ]
    def get_run(self, run_id: str) -> dict[str, object]:
        run_id = safe_run_id(run_id)
        manifest = self._manifest(run_id)
        metrics = self.metrics(run_id)
        contract = self.agent_contract(run_id)
        return {
            "manifest": manifest.to_dict(),
            "metrics": metrics,
            "application": self.application(run_id).to_dict(),
            "agent_contract": (
                contract.to_dict() if contract is not None else {}),
            "channel": self.channel(run_id),
        }
    def channel(self, run_id: str) -> dict[str, object]:
        """Return Channel binding metadata associated with one run."""
        run_id = safe_run_id(run_id)
        manifest = self._manifest(run_id)
        application = self.application(run_id)
        metadata = dict(application.metadata)
        task_id = ""
        for event in self.events_after(run_id, 0, limit=1_000):
            if event.name != "run_started":
                continue
            task_id = str(event.payload.get("task_id") or "")
            break
        binding: Mapping[str, object] = {}
        if self.channel_bindings_path.is_file():
            try:
                raw = json.loads(
                    self.channel_bindings_path.read_text(encoding="utf-8"))
                raw_bindings = (
                    raw.get("bindings")
                    if isinstance(raw, Mapping) else None)
                if isinstance(raw_bindings, Mapping):
                    for value in raw_bindings.values():
                        if not isinstance(value, Mapping):
                            continue
                        if (
                            task_id
                            and str(value.get("active_task_id") or "")
                            == task_id
                        ) or (
                            manifest.session_id
                            and str(value.get("session_id") or "")
                            == manifest.session_id
                        ):
                            binding = value
                            break
            except (OSError, json.JSONDecodeError):
                binding = {}
        channel_id = str(
            metadata.get("channel_id")
            or binding.get("channel_id")
            or application.trigger.value)
        raw_capabilities = binding.get("capabilities")
        return {
            "connected": bool(binding),
            "channel_id": channel_id,
            "thread_id": str(
                metadata.get("channel_thread_id")
                or binding.get("thread_id")
                or ""),
            "external_user_id": str(
                metadata.get("external_user_id")
                or binding.get("principal_id")
                or ""),
            "principal_id": str(binding.get("principal_id") or ""),
            "session_id": str(
                binding.get("session_id") or manifest.session_id or ""),
            "active_task_id": str(
                binding.get("active_task_id") or task_id),
            "event_cursor": str(binding.get("event_cursor") or ""),
            "capabilities": (
                dict(raw_capabilities)
                if isinstance(raw_capabilities, Mapping)
                else {}),
            "input_kind": str(metadata.get("input_kind") or ""),
            "trigger": application.trigger.value,
        }
    def agent_contract(self, run_id: str) -> Optional[AgentContract]:
        """Read the frozen task contract from a run's start event."""
        run_id = safe_run_id(run_id)
        for event in self.events_after(run_id, 0, limit=1_000):
            if event.name != "run_started":
                continue
            raw = event.payload.get("agent_contract")
            if not isinstance(raw, Mapping) or not raw:
                return None
            try:
                return AgentContract.from_dict(raw)
            except (TypeError, ValueError):
                return None
        return None
    def application(self, run_id: str) -> ApplicationRequest:
        """Read a run's application contract or build a legacy WebUI view."""
        run_id = safe_run_id(run_id)
        manifest = self._manifest(run_id)
        events = self.events_after(run_id, 0, limit=1_000)
        for event in events:
            if event.name != "run_started":
                continue
            raw = event.payload.get("application")
            if isinstance(raw, Mapping) and raw:
                try:
                    return ApplicationRequest.from_mapping(raw)
                except (TypeError, ValueError):
                    break
            input_text = str(event.payload.get("input") or "")
            return ApplicationRequestFactory.from_input_source(
                "webui",
                goal=input_text or "[legacy run without recorded goal]",
                metadata={
                    "run_id": run_id,
                    "legacy": True,
                    "run_mode": manifest.run_mode,
                },
            )
        return ApplicationRequestFactory.from_input_source(
            "webui",
            goal="[run has no application event]",
            metadata={"run_id": run_id, "legacy": True},
        )
    def runtime_release(self, run_id: str) -> RuntimeReleaseManifest:
        release = self._manifest(safe_run_id(run_id)).runtime_release
        if not isinstance(release, RuntimeReleaseManifest):
            raise ValueError(f"run 未记录 RuntimeReleaseManifest: {run_id}")
        return release
    def outcomes(self, *, limit: int = 10_000) -> tuple[BusinessOutcome, ...]:
        return self.outcome_store.list(limit=limit)
    def record_outcome(
        self,
        raw: Mapping[str, object],
    ) -> BusinessOutcome:
        return self.outcome_store.record(BusinessOutcome.from_mapping(raw))
    def _events_by_trace(self) -> dict[str, list[EventEnvelope]]:
        events_by_trace: dict[str, list[EventEnvelope]] = {}
        for summary in self.list_runs(limit=1_000):
            run_id = str(summary.get("run_id") or "")
            if not run_id:
                continue
            for event in self.events_after(run_id, 0, limit=50_000):
                if event.trace_id:
                    events_by_trace.setdefault(
                        event.trace_id, []).append(event)
        return events_by_trace
    def slo(self) -> dict[str, object]:
        outcomes = self.outcomes()
        snapshot = self.slo_monitor.evaluate_all(
            outcomes, self._events_by_trace())
        payload = snapshot.to_dict()
        payload["alert_state"] = load_slo_alert_state(self.layout)
        return payload
    def reliability(self) -> dict[str, object]:
        """Unified reliability scorecard over production outcomes and traces."""
        outcomes = self.outcomes()
        report = self.outcome_evaluator.evaluate(
            outcomes,
            self._events_by_trace(),
            min_samples=self.slo_config.thresholds.min_samples,
        )
        return build_agent_reliability_report(
            report,
            thresholds=self.slo_config.thresholds,
        ).to_dict()
    def logs(
        self, *, limit: int = 500, run_id: str = "", trace_id: str = "",
        severity_min: str = "", source: str = "", query_text: str = "",
        session_id: str = "", order: str = "desc",
    ) -> list[dict[str, object]]:
        """Query structured evaluation logs, with legacy events fallback."""
        path = self.layout.observability_logs
        session_runs = [str(item.get("run_id") or "")
            for item in self.list_runs(limit=1_000)
            if item.get("run_id") and (
                not session_id
                or str(item.get("session_id") or "") == session_id)]
        run_ids = frozenset(session_runs) if session_id else None
        records = (
            read_log_records(
                path, limit=limit, run_id=run_id, trace_id=trace_id,
                severity_min=severity_min, source=source,
                query_text=query_text, run_ids=run_ids, order=order)
            if path.is_file() else ()
        )
        if not records:
            events: list[EventEnvelope] = []
            for rid in session_runs:
                events.extend(self.events_after(rid, 0, limit=50_000))
            derived = [record for event in events
                for record in log_records_from_event(event)]
            records = filter_log_records(
                derived, limit=limit, run_id=run_id, trace_id=trace_id,
                severity_min=severity_min, source=source,
                query_text=query_text, run_ids=run_ids, order=order)
        return [item.to_dict() for item in records]
    def loop_depth(self) -> dict[str, object]:
        """Aggregate agent loop step depth and phase transitions."""
        events: list[EventEnvelope] = []
        for summary in self.list_runs(limit=1_000):
            run_id = str(summary.get("run_id") or "")
            if not run_id:
                continue
            events.extend(self.events_after(run_id, 0, limit=50_000))
        return build_loop_depth_report(events).to_dict()
    def retry_rates(self) -> dict[str, object]:
        """Compute LLM/tool retry rate and retry success rate."""
        events: list[EventEnvelope] = []
        for summary in self.list_runs(limit=1_000):
            run_id = str(summary.get("run_id") or "")
            if not run_id:
                continue
            events.extend(self.events_after(run_id, 0, limit=50_000))
        return build_retry_rate_report(events).to_dict()
    def error_rates(self) -> dict[str, object]:
        """Classify timeout/rate-limit/validation/tool/format error rates."""
        events: list[EventEnvelope] = []
        for summary in self.list_runs(limit=1_000):
            run_id = str(summary.get("run_id") or "")
            if not run_id:
                continue
            events.extend(self.events_after(run_id, 0, limit=50_000))
        return build_error_rate_report(events).to_dict()
    def token_budget(self, *, now: float | None = None) -> dict[str, object]:
        """Aggregate token consumption and evaluate budget/rate alerts."""
        records: list[TokenUsageRecord] = []
        for summary in self.list_runs(limit=1_000):
            run_id = str(summary.get("run_id") or "")
            if not run_id:
                continue
            records.extend(token_usage_records_from_events(
                self.events_after(run_id, 0, limit=50_000),
                run_id=run_id,
            ))
        return build_token_budget_report(
            records, self.token_budget_config, now=now).to_dict()
    def llm_latency(self, *, limit_runs: int = 1_000) -> dict[str, object]:
        """Aggregate per-attempt LLM latency percentiles from persisted runs."""
        latencies: list[float] = []
        ttfts: list[float] = []
        groups: dict[tuple[str, str], dict[str, list[float]]] = {}
        for summary in self.list_runs(limit=limit_runs):
            run_id = str(summary.get("run_id") or "")
            if not run_id:
                continue
            for event in self.events_after(run_id, 0, limit=50_000):
                if event.name != "llm_attempt_completed":
                    continue
                payload = event.payload
                provider = str(payload.get("provider") or "unknown")
                model = str(
                    payload.get("model")
                    or payload.get("requested_model")
                    or "unknown")
                value = _float(
                    payload.get("total_duration_ms")
                    or payload.get("duration_ms"))
                if value <= 0.0:
                    started = _float(payload.get("started_at"))
                    finished = _float(payload.get("finished_at"))
                    if finished > started:
                        value = (finished - started) * 1000.0
                bucket = groups.setdefault(
                    (provider, model), {"latency": [], "ttft": []})
                if value > 0.0:
                    latencies.append(value)
                    bucket["latency"].append(value)
                ttft = _float(payload.get("ttft_ms"))
                if ttft > 0.0:
                    ttfts.append(ttft)
                    bucket["ttft"].append(ttft)
        latency_distribution = _latency_distribution(latencies)
        ttft_distribution = _latency_distribution(ttfts)
        routes = [
            {
                "provider": provider,
                "model": model,
                "total_attempts": len(samples["latency"]),
                "latency": _latency_distribution(samples["latency"]),
                "ttft": _latency_distribution(samples["ttft"]),
            }
            for (provider, model), samples in sorted(groups.items())
        ]
        return {
            "total_attempts": len(latencies),
            "latency": latency_distribution,
            "ttft": ttft_distribution,
            "attempt_latency_distribution": latency_distribution,
            "attempt_ttft_distribution": ttft_distribution,
            "latency_p50_ms": latency_distribution["p50_ms"],
            "latency_p95_ms": latency_distribution["p95_ms"],
            "latency_p99_ms": latency_distribution["p99_ms"],
            "ttft_p50_ms": ttft_distribution["p50_ms"],
            "ttft_p95_ms": ttft_distribution["p95_ms"],
            "ttft_p99_ms": ttft_distribution["p99_ms"],
            "routes": routes,
        }
    def diff_runtime_releases(
        self,
        left_run_id: str,
        right_run_id: str,
    ) -> dict[str, object]:
        return self.runtime_release(left_run_id).diff(
            self.runtime_release(right_run_id))
    def read_events(
        self,
        run_id: str,
        *,
        after: int = 0,
        limit: int = 10_000,
    ) -> list[dict[str, Any]]:
        path = self._events_path(safe_run_id(run_id))
        if not path.is_file():
            return []
        output: list[dict[str, Any]] = []
        maximum = max(1, min(int(limit), 50_000))
        floor = max(0, int(after))
        try:
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    if len(output) >= maximum:
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        raw = json.loads(line)
                        if not isinstance(raw, Mapping):
                            continue
                        envelope = EventEnvelope.from_dict(raw)
                    except (ValueError, TypeError, json.JSONDecodeError):
                        continue
                    if envelope.sequence > floor:
                        output.append(envelope.to_dict())
        except OSError:
            return output
        return output
    def events_after(
        self,
        run_id: str,
        after: int,
        *,
        limit: int = 5_000,
    ) -> list[EventEnvelope]:
        return [
            EventEnvelope.from_dict(raw)
            for raw in self.read_events(run_id, after=after, limit=limit)
        ]
    def metrics(self, run_id: str) -> dict[str, object]:
        manifest = self._manifest(run_id)
        events = self.events_after(run_id, 0, limit=50_000)
        counts: dict[str, int] = {}
        input_tokens = 0
        output_tokens = 0
        tool_calls = 0
        errors = 0
        status = "running"
        last_timestamp = manifest.started_at
        for event in events:
            counts[event.kind] = counts.get(event.kind, 0) + 1
            last_timestamp = max(last_timestamp, event.timestamp)
            if event.name == "llm_response_received":
                usage = event.payload.get("usage")
                if isinstance(usage, Mapping):
                    input_tokens += _int(usage.get("input_tokens"))
                    output_tokens += _int(usage.get("output_tokens"))
            elif event.name == "tool_call_completed":
                tool_calls += 1
                if bool(event.payload.get("is_error")):
                    errors += 1
            elif event.name == "run_finished":
                status = "completed"
            elif event.name == "run_cancelled":
                status = "cancelled"
            elif event.name == "error_occurred":
                status = "failed"
                errors += 1
        if not events:
            # 没有事件 ≠ 正在运行：可能是刚启动还没发消息，也可能是进程已经退出
            # （manifest 只有 start 时写入）。用宽限期把两者区分开，避免面板
            # 永远显示 RUNNING + 全 0 的"看起来坏了"状态。
            idle = max(0.0, time.time() - manifest.started_at)
            status = "starting" if idle <= IDLE_GRACE_SECONDS else "stale"
        sequence = events[-1].sequence if events else 0
        gaps = 0
        expected = 1
        for event in events:
            if event.sequence != expected:
                gaps += 1
            expected = event.sequence + 1
        return {
            "run_id": manifest.run_id,
            "status": status,
            "started_at": manifest.started_at,
            "last_event_at": last_timestamp,
            "duration_ms": max(0.0, (last_timestamp - manifest.started_at) * 1000),
            "event_count": len(events),
            "has_events": bool(events),
            "last_sequence": sequence,
            "sequence_gaps": gaps,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "tool_calls": tool_calls,
            "errors": errors,
            "event_kinds": counts,
        }
    def semantic_trace(self, run_id: str) -> dict[str, object]:
        run_id = safe_run_id(run_id)
        events = self.events_after(run_id, 0, limit=50_000)
        return build_semantic_trace(events).to_dict()
    def span_health(self, run_id: str) -> dict[str, object]:
        events = self.events_after(safe_run_id(run_id), 0, limit=50_000)
        return build_span_health_report(build_semantic_trace(events), events=events)
    def business_flows(self, *, session_id: str = "", run_id: str = "") -> dict[str, object]:
        return business_flow_report(
            self, session_id=session_id,
            run_id=safe_run_id(run_id) if run_id else "")
    def trace_diff(self, success_run_id: str, failed_run_id: str) -> dict[str, object]:
        return trace_diff_report(self, success_run_id=safe_run_id(success_run_id),
                                 failed_run_id=safe_run_id(failed_run_id))
    def memory_operations(self, *, run_id: str = "", session_id: str = "", trace_id: str = "", turn_id: str = "", operation: str = "", action: str = "", memory_id: str = "", status: str = "", order: str = "desc", include_user: bool = False, limit: int = 500) -> dict[str, object]:
        return memory_operations_report(self.workspace_root, run_id=run_id, session_id=session_id, trace_id=trace_id, turn_id=turn_id, operation=operation, action=action, memory_id=memory_id, status=status, order=order, include_user=include_user, limit=limit)
    def execution_health(self, run_id: str) -> dict[str, object]:
        """Build a read-only health and efficiency projection for one run."""
        run_id = safe_run_id(run_id)
        manifest = self._manifest(run_id)
        events = self.events_after(run_id, 0, limit=50_000)
        trace = build_semantic_trace(events)
        task_id = _run_task_id(events)
        outcome = self._latest_outcome(
            trace_id=trace.trace_id,
            task_id=task_id,
        )
        session_usage = self._session_usage(
            manifest.session_id,
            current_trace=trace,
        )
        return build_execution_health(
            trace,
            events=events,
            visible_outputs=self.visible_output_observations(run_id),
            business_outcome=outcome,
            session_usage=session_usage,
            request_started_at=manifest.started_at,
        ).to_dict()
    def tool_execution_diagnosis(
        self,
        run_id: str,
    ) -> dict[str, object]:
        """Project one run's Tool execution evidence without changing it."""
        run_id = safe_run_id(run_id)
        events = self.events_after(run_id, 0, limit=50_000)
        audit_records: tuple[Mapping[str, object], ...] = ()
        audit_chain_valid = False
        audit_error = ""
        try:
            if self.audit_reader is None:
                raise RuntimeError("audit reader 未注入")
            audit_records = tuple(self.audit_reader.query(
                AuditEntityQuery(
                    run_id=run_id,
                    event_type="runtime_side_effect",
                    limit=50_000,
                )))
            audit_chain_valid = self.audit_path.is_file()
        except Exception as exc:
            audit_error = f"{type(exc).__name__}: {exc}"
        return build_tool_execution_diagnosis(
            events,
            audit_records=audit_records,
            audit_chain_valid=audit_chain_valid,
            audit_error=audit_error,
        ).to_dict()
    def visible_output_observations(
        self,
        run_id: str,
    ) -> tuple[VisibleOutputObservation, ...]:
        """Read content-free user-visibility acknowledgements."""
        path = self._visible_output_path(safe_run_id(run_id))
        if not path.is_file():
            return ()
        output: list[VisibleOutputObservation] = []
        try:
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    if len(output) >= 2_000:
                        break
                    raw = line.strip()
                    if not raw:
                        continue
                    try:
                        value = json.loads(raw)
                        if not isinstance(value, Mapping):
                            continue
                        output.append(VisibleOutputObservation(
                            kind=str(value.get("kind") or ""),
                            observed_at=float(
                                value.get("observed_at") or 0.0),
                            event_id=str(value.get("event_id") or ""),
                            sequence=int(value.get("sequence") or 0),
                            source=str(value.get("source") or "webui"),
                        ))
                    except (TypeError, ValueError, json.JSONDecodeError):
                        continue
        except OSError:
            return ()
        return tuple(output)
    def record_visible_output(
        self,
        run_id: str,
        raw: Mapping[str, object],
    ) -> dict[str, object]:
        """Persist one browser visibility acknowledgement outside the journal."""
        run_id = safe_run_id(run_id)
        manifest = self._manifest(run_id)
        observed_at = _float(raw.get("observed_at"))
        received_at = time.time()
        if (
            not (manifest.started_at <= observed_at <= received_at + 300.0)
        ):
            raise ValueError("visible output observed_at 不在 Run 时间范围内")
        observation = VisibleOutputObservation(
            kind=str(raw.get("kind") or ""),
            observed_at=observed_at,
            event_id=str(raw.get("event_id") or ""),
            sequence=_int(raw.get("sequence")),
            source="webui",
        )
        row = {
            **observation.to_dict(),
            "schema_version": 1,
            "run_id": run_id,
            "received_at": received_at,
        }
        path = self._visible_output_path(run_id)
        with self._visible_output_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(
                path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o600,
            )
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(
                    row, ensure_ascii=False, separators=(",", ":")))
                handle.write("\n")
        return row
    def _run_summary(self, manifest: RunManifest) -> dict[str, object]:
        return {
            **manifest.to_dict(),
            "has_events": self._events_path(manifest.run_id).is_file(),
        }
    def _manifest(self, run_id: str) -> RunManifest:
        path = self.runs_root / run_id / "manifest.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise KeyError(f"run 不存在: {run_id}") from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"run manifest 无法读取: {run_id}: {exc}") from exc
        if not isinstance(raw, Mapping):
            raise ValueError("run manifest 顶层必须是 object")
        return RunManifest.from_dict(raw)
    def _events_path(self, run_id: str) -> Path:
        return self.runs_root / run_id / "events.jsonl"
    def _visible_output_path(self, run_id: str) -> Path:
        return self.runs_root / run_id / "visible-output.jsonl"
    def _latest_outcome(
        self,
        *,
        trace_id: str,
        task_id: str,
    ) -> BusinessOutcome | None:
        matches = [
            item for item in self.outcomes()
            if (
                (trace_id and item.trace_id == trace_id)
                or (task_id and item.task_id == task_id)
            )
        ]
        if not matches:
            return None
        return max(matches, key=lambda item: (
            item.recorded_at, item.outcome_id))
    def _session_usage(
        self,
        session_id: str,
        *,
        current_trace: AgentSemanticTrace,
    ) -> UsageProjection:
        if not session_id:
            return build_session_usage((current_trace,))
        traces = []
        for path in list(self.runs_root.glob("*/manifest.json"))[:1_000]:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(raw, Mapping):
                    continue
                manifest = RunManifest.from_dict(raw)
                if manifest.session_id != session_id:
                    continue
                events = self.events_after(
                    manifest.run_id, 0, limit=50_000)
                traces.append(build_semantic_trace(events))
            except (OSError, TypeError, ValueError, json.JSONDecodeError):
                continue
        if not any(item.trace_id == current_trace.trace_id for item in traces):
            traces.append(current_trace)
        return build_session_usage(traces, session_id=session_id)
def _int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    return 0
def _float(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    return 0.0
def _run_task_id(events: Iterable[EventEnvelope]) -> str:
    for event in events:
        if event.name == "run_started":
            return str(event.payload.get("task_id") or "")
    return ""
def summarize_event_gaps(events: Iterable[EventEnvelope]) -> int:
    gaps = 0
    expected = 1
    for event in events:
        if event.sequence != expected:
            gaps += 1
        expected = event.sequence + 1
    return gaps
def _percentile(values: Iterable[float], fraction: float) -> float | None:
    ordered = sorted(float(item) for item in values)
    if not ordered:
        return None
    index = min(
        len(ordered) - 1,
        max(0, math.ceil(fraction * len(ordered)) - 1),
    )
    return round(ordered[index], 3)
def _latency_distribution(
    values: Iterable[float],
) -> dict[str, int | float | None]:
    items = list(values)
    return {
        "count": len(items),
        "p50_ms": _percentile(items, 0.50),
        "p95_ms": _percentile(items, 0.95),
        "p99_ms": _percentile(items, 0.99),
    }

__all__ = ["DashboardStore", "safe_run_id", "summarize_event_gaps"]
