"""Local-first Agent observability and ablation experiments.

The package is an outer adapter.  Agent, provider and tool layers never import
it, and failures in its journal/gateway cannot propagate into an Agent turn.
"""

from .journal import (
    LocalLogSink,
    ObservabilitySink,
    StructuredLogHandler,
    filter_log_records,
    read_log_records,
)
from .models import log_records_from_event
from .cost_governance import LocalCostLedger
from .metrics import (
    BurnRateSnapshot,
    ErrorBudgetSnapshot,
    SLOAlert,
    SLOBurnRateWindow,
    SLOMonitor,
    SLORule,
    SLORuleSet,
    SLOScope,
    SLOSnapshot,
    SLOThresholds,
)
from .execution_health import build_execution_health, build_session_usage
from .metric_export import CompositeMetricExporter, InMemoryMetricExporter
from .models import EventEnvelope, RunManifest, RuntimeReleaseManifest
from .outcomes import (
    OutcomeEvaluator,
    OutcomeStore,
    build_agent_reliability_report,
    build_error_rate_report,
)
from .projection import EventProjector, build_retry_rate_report
from .otel_semconv import (
    OTEL_GENAI_MAPPING_VERSION,
    OTelMappedMetric,
    OTelSemanticMapper,
)
from .otel_export import (
    OTelExportConfig,
    OTelExportConfigError,
    OTelExportError,
    OTelExporter,
    OTelMetricExporter,
)
from .retention import (
    RetentionResult,
    SLOAlertManager,
    SLOBackgroundMonitor,
    TraceRetentionPolicy,
    load_slo_alert_state,
)
from .settings import SLOAlertRoute, SLOConfig, SLONotifier
from .semantic_subagent import build_trace_diff_report
from .semantic_trace import build_semantic_trace
from .tool_diagnostics import (
    build_loop_depth_report,
    build_tool_execution_diagnosis,
)
from .tool_sandbox_metrics import ToolSandboxMetricRecorder

__all__ = [
    "BurnRateSnapshot",
    "CompositeMetricExporter",
    "ErrorBudgetSnapshot",
    "EventEnvelope",
    "LocalCostLedger",
    "LocalLogSink",
    "ObservabilitySink",
    "StructuredLogHandler",
    "InMemoryMetricExporter",
    "OTEL_GENAI_MAPPING_VERSION",
    "OTelExportConfig",
    "OTelExportConfigError",
    "OTelExportError",
    "OTelExporter",
    "OTelMappedMetric",
    "OTelMetricExporter",
    "OTelSemanticMapper",
    "OutcomeEvaluator",
    "OutcomeStore",
    "RetentionResult",
    "RunManifest",
    "RuntimeReleaseManifest",
    "SLOAlert",
    "SLOAlertManager",
    "SLOAlertRoute",
    "SLOBackgroundMonitor",
    "SLOBurnRateWindow",
    "SLOConfig",
    "SLOMonitor",
    "SLONotifier",
    "SLORule",
    "SLORuleSet",
    "SLOScope",
    "SLOSnapshot",
    "SLOThresholds",
    "build_trace_diff_report",
    "TraceRetentionPolicy",
    "ToolSandboxMetricRecorder",
    "build_agent_reliability_report",
    "build_error_rate_report",
    "build_loop_depth_report",
    "build_retry_rate_report",
    "build_execution_health",
    "filter_log_records",
    "load_slo_alert_state",
    "log_records_from_event",
    "read_log_records",
    "build_session_usage",
    "build_semantic_trace",
    "build_tool_execution_diagnosis",
]
