"""Local-first Agent observability and ablation experiments.

The package is an outer adapter.  Agent, provider and tool layers never import
it, and failures in its journal/gateway cannot propagate into an Agent turn.
"""

from .journal import ObservabilitySink
from .cost_governance import LocalCostLedger
from .metrics import SLOAlert, SLOMonitor, SLOSnapshot, SLOThresholds
from .execution_health import build_execution_health, build_session_usage
from .metric_export import InMemoryMetricExporter
from .models import EventEnvelope, RunManifest, RuntimeReleaseManifest
from .outcomes import OutcomeEvaluator, OutcomeStore
from .otel_semconv import (
    OTEL_GENAI_MAPPING_VERSION,
    OTelMappedMetric,
    OTelSemanticMapper,
)
from .retention import RetentionResult, TraceRetentionPolicy
from .semantic_trace import build_semantic_trace

__all__ = [
    "EventEnvelope",
    "LocalCostLedger",
    "ObservabilitySink",
    "InMemoryMetricExporter",
    "OTEL_GENAI_MAPPING_VERSION",
    "OTelMappedMetric",
    "OTelSemanticMapper",
    "OutcomeEvaluator",
    "OutcomeStore",
    "RetentionResult",
    "RunManifest",
    "RuntimeReleaseManifest",
    "SLOAlert",
    "SLOMonitor",
    "SLOSnapshot",
    "SLOThresholds",
    "TraceRetentionPolicy",
    "build_execution_health",
    "build_session_usage",
    "build_semantic_trace",
]
