"""Runtime infrastructure wiring extracted from the core build stage.

These helpers only build and connect infrastructure adapters; the stage keeps
ownership of ordering, configuration lookup and failure handling.
"""
from __future__ import annotations


from krelcode.core.layout import WorkspaceLayout
import os
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, cast

from krelcode.execution.capabilities.registry import CapabilityRegistry
from krelcode.contracts.tool import ToolServices
from krelcode.scheduling.runtime.environment.resources import EnvironmentResourceRegistry
from krelcode.scheduling.runtime.environment.local import LocalEnvironmentProvisioner
from krelcode.execution.mcp.task_runtime import TaskMCPRuntime
from krelcode import __version__
from krelcode.core.redact import SecretRedactor
from krelcode.observability.models import stable_hash
from krelcode.observability.metric_export import CompositeMetricExporter, InMemoryMetricExporter
from krelcode.observability.otel_export import OTelExportConfig, OTelExportConfigError, OTelExportError, OTelExporter, OTelMetricExporter
from krelcode.observability import (
    LocalLogSink,
    ObservabilitySink,
    RunManifest,
)
from krelcode.contracts.trace import TraceContext
from krelcode.observability.retention import TraceRetentionPolicy
from krelcode.observability.settings import ObservabilityOptions
from krelcode.decision.local_policy import LocalPolicy
from krelcode.execution.safety.credentials import LocalCredentialBroker
from krelcode.execution.safety.egress import LocalEgressProxyBroker, egress_enforcement_from_mapping
from krelcode.execution.safety.sandbox import ExecutionSandbox
from krelcode.state.storage.storage_lifecycle import LocalStorageLifecycleRegistry
from krelcode.state.storage.storage_lifecycle_metrics_store import LocalStorageLifecycleMetricsStore


def _memory_operation_metric_callback(
    observability: ObservabilitySink,
) -> Callable[[object], None]:
    def callback(record: object) -> None:
        metadata = getattr(record, "metadata", {})
        metadata_map = metadata if isinstance(metadata, Mapping) else {}
        action = str(getattr(record, "action", "") or "")
        outcome = str(metadata_map.get("status") or (
            "failed" if action.endswith("_failed")
            else "blocked" if action.endswith("_blocked")
            else "ok"))
        observability.record_memory_operation(
            operation=str(getattr(record, "operation", "") or ""),
            outcome=outcome,
        )
    return callback


def _memory_health_metric_callback(
    observability: ObservabilitySink,
) -> Callable[[object], None]:
    def callback(report: object) -> None:
        freshness = getattr(report, "freshness", None)
        for item in getattr(freshness, "entries", ()) or ():
            metric = getattr(item, "freshness", None)
            expired = bool(getattr(metric, "expired", False))
            verified = bool(getattr(metric, "verified", False))
            status = "expired" if expired else (
                "verified" if verified else "unverified")
            observability.record_metric_value(
                "krelcode.memory.health.freshness_age",
                float(getattr(metric, "age_seconds", 0.0) or 0.0),
                {
                    "scope": str(getattr(item, "scope", "unknown") or "unknown"),
                    "status": status,
                },
                buckets=(60.0, 3600.0, 86400.0, 604800.0, 2592000.0),
            )
        retrieval = getattr(report, "retrieval_quality", None)
        for sample in getattr(retrieval, "samples", ()) or ():
            average = float(getattr(sample, "average_relevance", 0.0) or 0.0)
            observability.record_metric_value(
                "krelcode.memory.health.retrieval_relevance",
                average,
                {"outcome": "low" if average < 0.35 else "ok"},
                buckets=(0.2, 0.4, 0.6, 0.8, 1.0),
            )
        consistency = getattr(report, "consistency", None)
        observability.record_metric_value(
            "krelcode.memory.health.consistency_conflicts",
            float(getattr(consistency, "conflict_pair_count", 0) or 0),
            {"scope": "all"},
            buckets=(0.0, 1.0, 2.0, 5.0, 10.0),
        )
        observability.record_metric_value(
            "krelcode.memory.health.audit_snapshots", 1.0, {"outcome": "ok"})
    return callback


def _trace_state_env(value: str) -> dict[str, str]:
    state: dict[str, str] = {}
    for item in str(value or "").split(","):
        key, separator, item_value = item.partition("=")
        if separator and key.strip():
            state[key.strip()] = item_value.strip()
    return state


def _mapping(value: object) -> dict[str, object] | None:
    return dict(value) if isinstance(value, Mapping) else None


@dataclass(frozen=True)
class RuntimeInfrastructure:
    services: ToolServices
    storage_lifecycle_metrics_store: LocalStorageLifecycleMetricsStore
    storage_lifecycle_registry: LocalStorageLifecycleRegistry
    environment_runtime: LocalEnvironmentProvisioner
    credential_broker: LocalCredentialBroker
    egress_proxy: Optional[LocalEgressProxyBroker]


def wire_runtime_infrastructure(
    *,
    workspace_root: Path,
    sandbox: object | None,
    redactor: SecretRedactor,
    browser_runtime: object | None,
    loop_services: ToolServices,
    local_policy: LocalPolicy,
    environment_config: Mapping[str, object],
    note: Callable[[str], None],
) -> RuntimeInfrastructure:
    """Build and connect storage, environment, credential and identity adapters."""
    storage_lifecycle_metrics_store = LocalStorageLifecycleMetricsStore(
        WorkspaceLayout.for_workspace(workspace_root).storage_metrics
    )
    storage_lifecycle_registry = LocalStorageLifecycleRegistry(
        WorkspaceLayout.for_workspace(workspace_root).storage_lifecycle
    )
    environment_runtime = LocalEnvironmentProvisioner(
        workspace_root,
        sandbox=cast(Optional[ExecutionSandbox], sandbox),
        redactor=redactor,
        supports_secret_broker=True,
        secret_delivery_modes=("env",),
        supports_browser=bool(getattr(
            getattr(browser_runtime, "options", None),
            "enabled",
            False,
        )),
        state_root=(
            WorkspaceLayout.for_workspace(workspace_root).environments
        ),
        log=note,
    )
    environment_runtime.storage_lifecycle_registry = (
        storage_lifecycle_registry)
    environment_runtime.storage_lifecycle_metrics_store = (
        storage_lifecycle_metrics_store)
    credential_broker = LocalCredentialBroker(
        lambda reference, _request: os.environ.get(
            reference.reference, ""))
    egress_proxy = (
        LocalEgressProxyBroker(
            str(environment_config["egress_proxy_url"]),
            strict=local_policy.enabled,
            enforcement_evidence=egress_enforcement_from_mapping(
                _mapping(environment_config.get("egress_enforcement"))),
        )
        if environment_config.get("egress_proxy_url") else None
    )
    from krelcode.decision.governance.agent_identity import AgentIdentityRegistry
    from krelcode.contracts.tool_execution import RuleBasedOutboundDataGuard
    agent_identity_registry = (
        AgentIdentityRegistry(
            WorkspaceLayout.for_workspace(workspace_root).agent_identities
        )
        if local_policy.enabled else None
    )
    updated_services = replace(
        loop_services,
        credentials=credential_broker,
        agent_identity_registry=agent_identity_registry,
        outbound_data_guard=RuleBasedOutboundDataGuard(
            forbidden_fragments=redactor.secrets,
        ),
    )
    return RuntimeInfrastructure(
        services=updated_services,
        storage_lifecycle_metrics_store=storage_lifecycle_metrics_store,
        storage_lifecycle_registry=storage_lifecycle_registry,
        environment_runtime=environment_runtime,
        credential_broker=credential_broker,
        egress_proxy=egress_proxy,
    )


async def build_observability_sink(
    *,
    context: Any,
    loop: Any,
    redactor: SecretRedactor,
    runtime_release: Any,
    tool_names: tuple[str, ...],
) -> Optional[ObservabilitySink]:
    """Build, start and attach the observability sink for this process."""
    observability: Optional[ObservabilitySink] = None
    options = ObservabilityOptions.from_args_and_config(
        context.args, context.config)
    if options.enabled:
        experiment = context.experiment
        provider_name = str(
            getattr(loop.llm, "name", type(loop.llm).__name__))
        model_name = str(getattr(loop.llm, "model", "") or "")
        run_id = (
            f"{int(time.time())}-{uuid.uuid4().hex[:12]}"
        )
        manifest = RunManifest(
            run_id=run_id,
            started_at=time.time(),
            workspace_root=str(loop.tool_context.workspace_root.resolve()),
            code_version=__version__,
            provider=provider_name,
            model=model_name,
            run_mode=context.run_mode.value,
            permission_mode=loop.tool_context.runtime.permission_mode.value,
            config_hash=stable_hash(context.config),
            tool_catalog_hash=stable_hash(tool_names),
            tool_names=tool_names,
            experiment_id=experiment.profile.id if experiment else "",
            experiment_name=experiment.profile.name if experiment else "",
            experiment_hash=(
                experiment.profile_hash if experiment is not None else ""),
            experiment_knobs=(
                dict(experiment.profile.knobs)
                if experiment is not None else {}),
            runtime_release=runtime_release,
            traceparent=os.environ.get("TRACEPARENT", ""),
            trace_state=_trace_state_env(os.environ.get("TRACESTATE", "")),
            metadata={
                "experiment_warnings": list(experiment.warnings)
                if experiment is not None else [],
            },
        )
        loop.set_observability_trace_context(
            TraceContext.from_traceparent(
                manifest.traceparent,
                trace_state=manifest.trace_state,
            ),
        )
        metric_exporters: list[Any] = [InMemoryMetricExporter()]
        trace_exporter: Optional[OTelExporter] = None
        try:
            otel_config = OTelExportConfig.from_config(context.config)
        except OTelExportConfigError as exc:
            context.note(
                f"[observability] OpenTelemetry 配置无效: {exc}；已禁用 OTel 导出")
        else:
            if otel_config.enabled:
                try:
                    trace_exporter = OTelExporter(otel_config)
                except OTelExportError as exc:
                    context.note(
                        f"[observability] OpenTelemetry 初始化失败: {exc}；"
                        "继续仅本地观测")
                else:
                    if otel_config.export_metrics:
                        metric_exporters.append(
                            OTelMetricExporter(trace_exporter))
                    context.note(
                        f"[observability] OpenTelemetry 导出已启用: "
                        f"{otel_config.endpoint}")
        metric_exporter = (
            metric_exporters[0]
            if len(metric_exporters) == 1
            else CompositeMetricExporter(metric_exporters)
        )
        layout = WorkspaceLayout.for_workspace(
            loop.tool_context.workspace_root)
        log_sink = LocalLogSink(
            layout.observability_logs,
            redactor=redactor,
        )
        observability = ObservabilitySink(
            loop.tool_context.workspace_root,
            manifest,
            redactor,
            queue_size=options.queue_size,
            max_string_chars=options.max_string_chars,
            max_collection_items=options.max_collection_items,
            include_text_previews=options.include_text_previews,
            capture_policy=options.capture_policy,
            retention_policy=TraceRetentionPolicy(
                sample_rate=options.sample_rate,
                debug_sample_rate=options.debug_sample_rate,
                tail_buffer_events=options.tail_buffer_events,
                long_tail_sequence_threshold=(
                    options.long_tail_sequence_threshold),
                keep_high_risk=options.keep_high_risk,
            ),
            on_drop=lambda reason: context.note(
                f"[observability] 事件未写入 journal（{reason}）；"
                "详情见 .krelcode/observability/runs/<run>/manifest.json"),
            metric_exporter=metric_exporter,
            trace_exporter=trace_exporter,
            log_sink=log_sink,
        )
        await observability.start()
        observability.attach(loop.bus)
        memory_store = getattr(loop, "memory_store", None) or getattr(
            getattr(getattr(loop, "services", None), "session", None),
            "memory",
            None,
        )
        recorder_getter = getattr(
            memory_store, "memory_operation_recorder", None)
        if callable(recorder_getter):
            recorder = recorder_getter()
            if recorder is not None:
                recorder.on_operation = _memory_operation_metric_callback(
                    observability)
        scheduler = getattr(loop, "memory_dream_scheduler", None)
        if scheduler is not None and hasattr(scheduler, "health_observer"):
            scheduler.health_observer = _memory_health_metric_callback(
                observability)
    return observability
