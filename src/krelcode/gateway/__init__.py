"""Independent LLM, MCP and Agent governance gateways."""

from krelcode.contracts.gateway_ports import MCPCallerAuthenticatorPort
from ..contracts.gateway_diagnostics import (
    GatewayDecisionObservation,
    GatewayDecisionStage,
    GatewayDeploymentProfile,
    GatewayFailureOrigin,
    GatewayInfrastructureObservation,
    GatewayStageDurations,
    MCPCallObservation,
    MCPTrafficClass,
)
from .agent import (
    AgentGateway,
    AgentGatewayError,
    AgentRoute,
    AgentRouteHealth,
)
from .audit import (
    ComplianceAuditGatewayAdapter,
    CompositeGatewayAudit,
    EventLogGatewayAudit,
    GatewayAuditUnavailable,
    GatewayAuditRecord,
    InMemoryGatewayAudit,
    NullGatewayAudit,
    StrictGatewayAudit,
)
from .llm import LLMGateway, LLMGatewayDenied, LLMGatewayError
from .llm_errors import (
    LLMGatewayBudgetExhausted,
    LLMGatewayContextLengthError,
)
from .health import LocalProviderHealth
from .metrics import InMemoryGatewayMetrics, NullGatewayMetrics
from .model_routing import (
    assess_route_switch_cost,
    decide_step_route,
    evaluate_route_autonomy,
    evaluate_route_autonomy_by_family,
)
from .metric_export import GatewayMetricTelemetry
from .attempt_diagnostics import (
    attempt_failure_origin,
    attempt_stage_durations,
)
from .mcp import MCPGateway, MCPGatewayError, ToolPolicy
from .mcp_auth import (
    MCPCallerAuthConfig,
    MCPCallerAuthError,
    MCPCallerTokenAuthenticator,
)
from .mcp_bridge import (
    bridge_conformance,
    bridge_header_policy_summary,
    rebuild_upstream_headers,
)
from .mcp_policy import MCPParameterPolicy
from .quota import InMemoryTenantQuota
from .runtime_metrics import build_task_runtime_metrics
from .task_cost import (
    TaskCostSummaryProjector,
    build_task_cost_report,
    build_task_cost_summary,
)
from .task_ledger import build_task_ledger_report
from .principal import PrincipalVerificationError
from .remote_agent import (
    RemoteAgentDispatchError,
    RemoteAgentTaskExecutor,
    contract_for_remote_task,
    remote_task_with_binding,
)
from .a2a import (
    A2AProtocolClientPort,
    A2APushReplayStorePort,
    A2APushVerifier,
    A2ARemoteAgentTransport,
    A2ATrustError,
    InMemoryA2APushReplayStore,
)

__all__ = [
    "AgentGateway",
    "AgentGatewayError",
    "AgentRoute",
    "AgentRouteHealth",
    "CompositeGatewayAudit",
    "ComplianceAuditGatewayAdapter",
    "EventLogGatewayAudit",
    "GatewayAuditRecord",
    "GatewayAuditUnavailable",
    "InMemoryGatewayAudit",
    "InMemoryTenantQuota",
    "InMemoryGatewayMetrics",
    "GatewayMetricTelemetry",
    "GatewayDecisionObservation",
    "GatewayDecisionStage",
    "GatewayDeploymentProfile",
    "GatewayFailureOrigin",
    "GatewayInfrastructureObservation",
    "GatewayStageDurations",
    "MCPCallObservation",
    "MCPTrafficClass",
    "attempt_failure_origin",
    "attempt_stage_durations",
    "LLMGateway",
    "LLMGatewayBudgetExhausted",
    "LLMGatewayContextLengthError",
    "LLMGatewayDenied",
    "LLMGatewayError",
    "LocalProviderHealth",
    "MCPGateway",
    "MCPGatewayError",
    "assess_route_switch_cost",
    "decide_step_route",
    "evaluate_route_autonomy",
    "evaluate_route_autonomy_by_family",
    "bridge_conformance",
    "bridge_header_policy_summary",
    "rebuild_upstream_headers",
    "MCPCallerAuthConfig",
    "MCPCallerAuthError",
    "MCPCallerTokenAuthenticator",
    "MCPParameterPolicy",
    "MCPCallerAuthenticatorPort",
    "NullGatewayAudit",
    "NullGatewayMetrics",
    "StrictGatewayAudit",
    "RemoteAgentDispatchError",
    "RemoteAgentTaskExecutor",
    "A2AProtocolClientPort",
    "A2APushReplayStorePort",
    "A2APushVerifier",
    "A2ARemoteAgentTransport",
    "A2ATrustError",
    "InMemoryA2APushReplayStore",
    "ToolPolicy",
    "contract_for_remote_task",
    "build_task_cost_report",
    "build_task_cost_summary",
    "TaskCostSummaryProjector",
    "build_task_ledger_report",
    "PrincipalVerificationError",
    "build_task_runtime_metrics",
    "remote_task_with_binding",
]
