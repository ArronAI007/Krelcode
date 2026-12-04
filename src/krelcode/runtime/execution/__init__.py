"""Canonical runtime execution facade."""

from krelcode.tools.runtime import (
    LocalToolRuntime,
    MCPRuntime,
    RemoteRuntime,
    SandboxRuntime,
)
from krelcode.tools.runtime.router import ExecutionRuntimeRouter
from .resources import LocalRuntimeResourceRegistry, RuntimeResourceAdapter
from .task_runtime import LocalRuntimeTaskHandle, LocalTaskRuntime
from .task_state_store import RuntimeStateStoreCorrupted
from .task_phase import (
    TaskPhaseHandler,
    TaskPhaseHandlerNotFound,
    TaskPhaseHandlerRegistry,
    TaskPhaseKey,
)
from ..orchestration.team.team_coordinator import (
    MemberPreflightResult,
    NoEligibleTeamMember,
    TeamCoordinator,
    TeamMessageTransportPort,
    TeamRuntimeSubmission,
    TeamSubmissionFactoryPort,
    TemplateTeamSubmissionFactory,
)
from ..orchestration.team.team_topology import TeamTopologyPolicy
from ..orchestration.team.team_authority import (
    authority_boundary,
    build_authority_snapshot,
    intersect_authority,
)
from ..orchestration.team.team_metrics import TeamMetricsReport, build_team_metrics
from ..orchestration.team.team_observability import (
    TeamObservationProjector,
    TeamObservabilityRecord,
    high_risk_audit_allows,
)
from ..orchestration.team.team_routing import (
    AgentRouteLike,
    TeamDynamicRouter,
    TeamRoutingCandidate,
    TeamRoutingDecision,
    TeamRoutingProposal,
)
from ..orchestration.team.team_adapters import (
    CodingAgentMemberAdapter,
    FrameworkAgentMemberAdapter,
    LocalTeamArtifactPublisher,
    PersonalAssistantMemberAdapter,
    TeamArtifactPublisherPort,
    TeamMemberAdapterPort,
    TeamMemberAdapterRegistry,
)
from .progress_commit import (
    DurableProgressCoalescer,
    PendingProgress,
    ProgressSink,
)
from .session_commit import (
    SessionCommitError,
    SessionCommitService,
    SessionTaskRuntimePort,
)
from .durable_recovery import (
    DurableTaskLocator,
    DurableTaskTakeoverCoordinator,
)
from .state_tiering import LocalStateTierManager
from .partitioned_task_store import LocalPartitionedTaskStateStore
from .task_commit_queue import LocalTaskCommitQueue
from .fair_scheduler import LocalFairTaskScheduler
from .task_notifications import LocalTaskNotificationHub
from .task_reconciler import TaskSchedulingReconciler
from .wait_gate import (
    PendingWaitGateAction,
    PendingWaitGateDecision,
    evaluate_pending_wait_gate,
)
from .task_rebuild import (
    TaskRebuildAction,
    TaskSchedulableRebuildResult,
    TaskSchedulingRebuildPolicy,
)
from .schedule_lease_store import LocalScheduleLeaseStore
from .schedule_store import LocalScheduleStore
from .schedule_scheduler import LocalScheduleScheduler
from .workflow_runner import (
    InMemoryWorkflowNodeExecutionStore,
    LocalWorkflowNodeExecutionStore,
    LocalWorkflowRunner,
    ResultReferenceOutputProjector,
    TemplateWorkflowSubmissionFactory,
    WaitStoreWorkflowWaitResolver,
)

__all__ = [
    "ExecutionRuntimeRouter",
    "LocalRuntimeTaskHandle",
    "LocalRuntimeResourceRegistry",
    "LocalTaskRuntime",
    "LocalToolRuntime",
    "MCPRuntime",
    "RemoteRuntime",
    "RuntimeResourceAdapter",
    "RuntimeCapacityExceeded",
    "RuntimeStateStoreCorrupted",
    "TaskPhaseHandler",
    "TaskPhaseHandlerNotFound",
    "TaskPhaseHandlerRegistry",
    "TaskPhaseKey",
    "NoEligibleTeamMember",
    "MemberPreflightResult",
    "TeamCoordinator",
    "TeamTopologyPolicy",
    "authority_boundary",
    "build_authority_snapshot",
    "intersect_authority",
    "TeamMetricsReport",
    "build_team_metrics",
    "TeamObservationProjector",
    "TeamObservabilityRecord",
    "high_risk_audit_allows",
    "AgentRouteLike",
    "TeamDynamicRouter",
    "TeamRoutingCandidate",
    "TeamRoutingDecision",
    "TeamRoutingProposal",
    "TeamMessageTransportPort",
    "TeamRuntimeSubmission",
    "TeamSubmissionFactoryPort",
    "TemplateTeamSubmissionFactory",
    "CodingAgentMemberAdapter",
    "FrameworkAgentMemberAdapter",
    "LocalTeamArtifactPublisher",
    "PersonalAssistantMemberAdapter",
    "TeamArtifactPublisherPort",
    "TeamMemberAdapterPort",
    "TeamMemberAdapterRegistry",
    "DurableProgressCoalescer",
    "PendingProgress",
    "ProgressSink",
    "SessionCommitError",
    "SessionCommitService",
    "SessionTaskRuntimePort",
    "DurableTaskLocator",
    "DurableTaskTakeoverCoordinator",
    "LocalStateTierManager",
    "LocalPartitionedTaskStateStore",
    "LocalTaskCommitQueue",
    "LocalFairTaskScheduler",
    "LocalTaskNotificationHub",
    "TaskSchedulingReconciler",
    "TaskRebuildAction",
    "TaskSchedulableRebuildResult",
    "TaskSchedulingRebuildPolicy",
    "LocalScheduleLeaseStore",
    "LocalScheduleStore",
    "LocalScheduleScheduler",
    "InMemoryWorkflowNodeExecutionStore",
    "LocalWorkflowNodeExecutionStore",
    "LocalWorkflowRunner",
    "ResultReferenceOutputProjector",
    "TemplateWorkflowSubmissionFactory",
    "WaitStoreWorkflowWaitResolver",
    "build_hitl_metrics",
    "PendingWaitGateAction",
    "PendingWaitGateDecision",
    "evaluate_pending_wait_gate",
    "SandboxRuntime",
]
