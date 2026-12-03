"""Durable team manifests, work ownership, findings and A2A messages.

The team contract is split by responsibility:

* ``team_enums``      — enumerated team / work-item / message states;
* ``team_membership`` — members, roles, adapters and runtime bindings;
* ``team_work``       — assignment, review, run, blocker and handoff;
* ``team_lifecycle``  — stop policy, revisions, findings and conflicts;
* ``team_message``    — message transport and delivery;
* ``team_work_item``  — the durable work item aggregate;
* ``team_manifest``   — manifest and topology decisions;
* ``team_state``      — the durable team state aggregate;
* ``team_context``    — bounded projections for a member turn.

This module stays the single stable import surface: every domain module
re-exports through it, so callers never need to know the split.
"""

from __future__ import annotations

from .team_enums import (
    MemberAdapterOperation,
    MemberAvailability,
    TeamArtifactStatus,
    TeamConflictStatus,
    TeamFindingSeverity,
    TeamFindingStatus,
    TeamMemberKind,
    TeamMembershipStatus,
    TeamMessageDeliveryStatus,
    TeamMessageKind,
    TeamMessageVisibility,
    TeamReviewDecision,
    TeamRevisionKind,
    TeamStatus,
    TeamStopAction,
    TeamTopology,
    TeamWorkItemStatus,
    WorkItemBlockerKind,
    WorkItemBlockerStatus,
    WorkItemRunReason,
    WorkItemRunStatus,
)

from .team_handoff import TeamHandoff
from .team_work import (
    WorkItemAssignment,
    WorkItemBlocker,
    WorkItemInputArtifactBinding,
    WorkItemOutputArtifactBinding,
    WorkItemReview,
    WorkItemRun,
)

from .team_lifecycle import (
    TeamConflict,
    TeamFinding,
    TeamRevision,
    TeamStopDecision,
    TeamStopPolicy,
)

from .team_message import (
    TeamMessage,
    TeamMessageTransportReceipt,
)

from .team_membership import (
    MemberAdapterManifest,
    MemberAdapterProbe,
    TeamArtifactDelivery,
    TeamInterface,
    TeamMember,
    TeamMemberRuntimeBinding,
    TeamMembershipRevision,
    TeamRoleDefinition,
)

from .team_work_item import (
    TeamWorkItem,
)

from .team_manifest import (
    TeamManifest,
    TeamTopologyDecision,
    TopologySelectionContext,
)

from .team_state import (
    TeamState,
)

from .team_context import (
    TeamCompletionProjection,
    TeamContextDependency,
    TeamContextOmission,
    TeamContextView,
)

__all__ = [
    "TeamMessageTransportReceipt",
    "MemberAdapterManifest",
    "MemberAdapterOperation",
    "MemberAdapterProbe",
    "MemberAvailability",
    "TeamInterface",
    "TeamArtifactDelivery",
    "TeamArtifactStatus",
    "TeamCompletionProjection",
    "TeamContextDependency",
    "TeamContextOmission",
    "TeamContextView",
    "TeamConflict",
    "TeamConflictStatus",
    "TeamFinding",
    "TeamFindingSeverity",
    "TeamFindingStatus",
    "TeamHandoff",
    "TeamManifest",
    "TeamMember",
    "TeamMemberKind",
    "TeamMemberRuntimeBinding",
    "TeamMembershipRevision",
    "TeamMembershipStatus",
    "TeamMessage",
    "TeamMessageDeliveryStatus",
    "TeamMessageKind",
    "TeamMessageVisibility",
    "TeamRevision",
    "TeamRevisionKind",
    "TeamReviewDecision",
    "TeamRoleDefinition",
    "TeamState",
    "TeamStatus",
    "TeamStopAction",
    "TeamStopDecision",
    "TeamStopPolicy",
    "TeamTopology",
    "TeamTopologyDecision",
    "TeamWorkItem",
    "TeamWorkItemStatus",
    "TopologySelectionContext",
    "WorkItemAssignment",
    "WorkItemBlocker",
    "WorkItemBlockerKind",
    "WorkItemBlockerStatus",
    "WorkItemInputArtifactBinding",
    "WorkItemOutputArtifactBinding",
    "WorkItemReview",
    "WorkItemRun",
    "WorkItemRunReason",
    "WorkItemRunStatus",
]
