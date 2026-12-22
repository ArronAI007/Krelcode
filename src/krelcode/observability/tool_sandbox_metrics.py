"""Low-cardinality Tool and Environment metrics from projected events."""

from __future__ import annotations

from typing import Mapping

from ..contracts.observability_metrics import (
    DEFAULT_LATENCY_BUCKETS_MS,
    MetricExporterPort,
    MetricObservation,
)
from .models import EventEnvelope


_BYTE_BUCKETS = (
    1_048_576.0,
    8_388_608.0,
    33_554_432.0,
    134_217_728.0,
    536_870_912.0,
    2_147_483_648.0,
    8_589_934_592.0,
)


class ToolSandboxMetricRecorder:
    """Emit bounded metrics without using call, trace or sandbox IDs as labels."""

    def __init__(self, exporter: MetricExporterPort) -> None:
        self.exporter = exporter

    def record(self, event: EventEnvelope) -> None:
        if event.name == "tool_call_completed":
            self._tool_completed(event)
        elif event.name == "environment_lifecycle_changed":
            self._environment_changed(event)

    def _tool_completed(self, event: EventEnvelope) -> None:
        payload = event.payload
        tool_call = payload.get("tool_call")
        tool_call = tool_call if isinstance(tool_call, Mapping) else {}
        execution = payload.get("execution")
        execution = execution if isinstance(execution, Mapping) else {}
        data = payload.get("data")
        data = data if isinstance(data, Mapping) else {}
        diagnostics = payload.get("diagnostics")
        diagnostics = diagnostics if isinstance(diagnostics, Mapping) else {}
        labels = {
            "tool_name": _bounded(
                str(tool_call.get("name") or "unknown")),
            "runtime": _bounded(
                str(execution.get("runtime") or "unknown")),
            "outcome": _outcome(execution, payload),
        }
        self._record("krelcode.tool.calls", 1.0, labels)
        duration = _number(execution.get("duration_ms"))
        if duration is not None:
            self._record(
                "krelcode.tool.duration",
                duration,
                labels,
                buckets=DEFAULT_LATENCY_BUCKETS_MS,
            )
        failure_labels = {
            **labels,
            "error_class": _bounded(str(
                execution.get("error_category")
                or diagnostics.get("error_kind")
                or ""
            ) or "none"),
        }
        error_class = failure_labels["error_class"].lower()
        if labels["outcome"] in {"failed", "denied"}:
            self._record("krelcode.tool.failures", 1.0, failure_labels)
        if "timeout" in error_class:
            self._record("krelcode.tool.timeouts", 1.0, failure_labels)
        if labels["outcome"] == "cancelled":
            self._record(
                "krelcode.tool.cancellations", 1.0, failure_labels)

        sandbox_backend = str(data.get("sandbox_backend") or "").strip().lower()
        if sandbox_backend and sandbox_backend != "none":
            isolation = str(
                data.get("sandbox_isolation_level")
                or ("static" if sandbox_backend == "static" else "os"))
            self._record("krelcode.tool.sandbox.commands", 1.0, {
                "tool_name": labels["tool_name"],
                "backend": _bounded(sandbox_backend),
                "isolation": _bounded(isolation),
                "permission_profile": _bounded(str(
                    data.get("sandbox_permission_profile") or "workspace")),
                "auto_user_install": (
                    "yes" if bool(data.get("sandbox_auto_user_install"))
                    else "no"),
                "isolated": (
                    "yes" if bool(data.get("sandbox_isolated")) else "no"),
            })

        termination = data.get("termination")
        if isinstance(termination, Mapping):
            command_duration = _number(termination.get("duration_ms"))
            if command_duration is not None:
                self._record(
                    "krelcode.tool.command.duration",
                    command_duration,
                    labels,
                    buckets=DEFAULT_LATENCY_BUCKETS_MS,
                )
            termination_name = _bounded(str(
                termination.get("termination") or "unknown"))
            command_labels = {
                "tool_name": labels["tool_name"],
                "runtime": labels["runtime"],
                "termination": termination_name,
                "exit_class": _exit_class(termination),
            }
            self._record(
                "krelcode.tool.command.terminations", 1.0, command_labels)
            resources = termination.get("resource_usage")
            resources = resources if isinstance(resources, Mapping) else {}
            peak_memory = _number(
                resources.get("peak_memory_bytes")
                or resources.get("max_rss_bytes"))
            if peak_memory is not None:
                self._record(
                    "krelcode.tool.command.peak_memory",
                    peak_memory,
                    {
                        "tool_name": labels["tool_name"],
                        "runtime": labels["runtime"],
                    },
                    buckets=_BYTE_BUCKETS,
                )
            peak_cpu = _number(
                resources.get("peak_cpu_ms")
                or resources.get("cpu_time_ms"))
            if peak_cpu is not None:
                self._record(
                    "krelcode.tool.command.peak_cpu",
                    peak_cpu,
                    {
                        "tool_name": labels["tool_name"],
                        "runtime": labels["runtime"],
                    },
                    buckets=DEFAULT_LATENCY_BUCKETS_MS,
                )

    def _environment_changed(self, event: EventEnvelope) -> None:
        payload = event.payload
        detail = payload.get("detail")
        detail = detail if isinstance(detail, Mapping) else {}
        labels = {
            "backend": _bounded(str(payload.get("backend") or "unknown")),
            "action": _bounded(str(payload.get("action") or "unknown")),
            "phase": _bounded(str(payload.get("phase") or "other")),
            "state": _bounded(str(payload.get("state") or "unknown")),
            "reuse_class": (
                "reuse"
                if bool(detail.get("pool_reuse"))
                else "cold_start"
                if bool(detail.get("cold_start"))
                else "not_applicable"
            ),
        }
        self._record("krelcode.environment.transitions", 1.0, labels)
        duration = _number(payload.get("duration_ms"))
        if duration is not None:
            self._record(
                "krelcode.environment.stage.duration",
                duration,
                labels,
                buckets=DEFAULT_LATENCY_BUCKETS_MS,
            )

    def _record(
        self,
        name: str,
        value: float,
        labels: Mapping[str, str],
        *,
        buckets: tuple[float, ...] = (),
    ) -> None:
        try:
            self.exporter.export(MetricObservation(
                name=name,
                value=value,
                labels=labels,
                buckets=buckets,
            ))
        except Exception:
            # Observability must never change Agent or Tool behavior.
            return


def _outcome(
    execution: Mapping[str, object],
    payload: Mapping[str, object],
) -> str:
    status = str(execution.get("status") or "").strip().lower()
    if status in {"cancelled", "canceled"}:
        return "cancelled"
    if bool(payload.get("is_error")):
        return "failed"
    if status in {"success", "succeeded", "accepted", "partial"}:
        return "succeeded"
    return status or "unknown"


def _exit_class(termination: Mapping[str, object]) -> str:
    name = str(termination.get("termination") or "").lower()
    if name == "success":
        return "success"
    if name == "nonzero_exit":
        return "nonzero"
    if name == "timeout":
        return "timeout"
    if name == "signal":
        return "signal"
    if name == "cancelled":
        return "cancelled"
    if name == "launch_error":
        return "launch_error"
    return "unknown"


def _number(value: object) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        parsed = float(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _bounded(value: str, limit: int = 120) -> str:
    normalized = value.replace("\x00", "").replace("\n", " ").strip()
    return (normalized or "unknown")[:limit]


__all__ = ["ToolSandboxMetricRecorder"]
