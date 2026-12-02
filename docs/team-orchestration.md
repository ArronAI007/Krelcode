# Team orchestration

Krelcode teams are deterministic coordination state, not a supervisor Agent
that approves every member action.

## Team manifest

`TeamManifest` binds one shared objective to:

- stable member IDs, roles, Agent Definitions and capability sets;
- tool, permission, MCP and model boundaries;
- the team owner and final approver;
- shared acceptance criteria, evidence and stop conditions;
- manifest version and digest.

The manifest is persisted with `TeamState` in `LocalTeamStore`. A restarted
process can therefore recover membership and responsibility without replaying
the conversation that originally formed the team.

`TeamRoleDefinition` separates professional capability from organizational
mandate. A role declares responsibilities, deliverables, required capabilities,
decision scope, escalation triggers, and whether it can execute, review or
accept work.

`WorkItemAssignment` separately records:

- executor member IDs;
- reviewer member IDs;
- observer member IDs;
- decision owner;
- required review roles.

Observers can inspect an assigned WorkItem but gain no execution or acceptance
authority. Reviewers may submit `WorkItemReview`; completion requires a latest
accepted review for every required review role and for the decision owner when
one is configured.

## Topology selection

`TeamTopologyPolicy` derives topology from work properties instead of letting a
model choose a preferred hierarchy:

| Condition | Selected topology |
|---|---|
| shared write Workspace or unsafe coordination | `supervisor_worker` |
| no shared writes and all read-only | `peer` if an arbiter exists |
| independent Worktrees | `peer` if an arbiter exists |
| at least two stable subteams with independent acceptance | `hierarchical` |

The policy records its reasons and coordination cost in the TeamManifest
metadata. The three values are alternatives, not levels: no task is “upgraded”
from supervisor to peer or hierarchical.

Topology-specific rules:

- Supervisor-Worker: the team owner/Coordinator aggregates findings and final
  work;
- Peer: creation requires an arbitration member or final approver; peer
  conflicts are owned/escalated to that arbiter;
- Hierarchical: parent completion waits for every declared child Team to reach
  `accepted` (or `archived`) with explicit acceptance.

`TeamTopologyPolicy.validate()` rejects peer topology without arbitration,
peer topology over a shared write Workspace, and hierarchical topology without
multiple declared subteams.

## Capability dispatch

`TeamCoordinator.dispatch_ready()`:

1. selects Work Items whose dependencies are completed;
2. filters members by role and required capabilities;
3. respects each member's `max_concurrency`;
4. prefers the existing owner, then the team owner when eligible;
5. uses stable member ID ordering for deterministic fallback;
6. submits one child RuntimeTask through `TeamSubmissionFactoryPort`.

`TemplateTeamSubmissionFactory` clones a RuntimeTask template with stable team,
Work Item and member identity. Local executors and existing
`RemoteAgentTaskExecutor` instances can share the same interface.

No supervisor model sits in the dispatch loop. Only missing capability, failed
work, conflicts and high-risk decisions require coordination or human input.

## Heterogeneous member adapters

`MemberAdapterManifest` declares the operations a concrete adapter can support:
submit, observe, stream, cancel, resume, retry, input requests and Artifact
upload/download. It also declares workspace/input/output modes and whether
Session continuation or remote Task binding is supported.

Adapter probes are persisted as `MemberAdapterProbe` records with an expiry and
individual checks. Coordinator preflight verifies:

- role and capability match;
- current adapter protocol supports `submit`;
- the requested Workspace mode is supported;
- the latest probe is healthy and unexpired;
- an existing member binding is not stale.

`TeamMemberRuntimeBinding` binds Team/WorkItem/member to local Runtime Task,
remote Task, Session, Workspace, Environment, event cursor and availability.
These identities remain separate even when one of them is empty.

Three adapter classes cover the common attachment modes:

- `CodingAgentMemberAdapter`: local Coding Agent using its native Harness;
- `FrameworkAgentMemberAdapter`: existing framework service through
  `RemoteAgentTransportPort` and `RemoteAgentTaskExecutor`;
- `PersonalAssistantMemberAdapter`: restricted local workspace assistant whose
  team Tools must be selected explicitly.

## Ownership and reassignment

Each `TeamWorkItem` persists the stable objective, current owner, revision
inputs, blockers and current result. Its `WorkItemRun` history records every
attempt independently:

- `INITIAL`, `RETRY`, `RECOVERY`, `REASSIGNMENT`, `REWORK`,
  `PLAN_CHANGE` and `REQUIREMENT_CHANGE`;
- executor, Runtime Task, Session, Workspace and Environment identities;
- input and output Artifact bindings, Evidence, cost and final outcome.

A retry never overwrites an earlier Run. An active Run that is reassigned,
blocked and recovered, or invalidated by a revision becomes `superseded`; a
completed or failed Run remains historical evidence.

### Member-scoped context

Team tasks carry a `TeamContextView` in application metadata. The view is built
from Team State for one member and one WorkItem and contains only:

- shared objective, constraints and acceptance criteria;
- the assigned WorkItem, current Run and membership revision;
- direct dependency results;
- current typed input/output Artifact bindings;
- open blockers and the latest incoming typed Handoff.

`TeamContextSource` renders this bounded projection through the normal
`ContextSource -> ContextAssembler -> ContextManifest` path. Full message
history, unrelated WorkItems, historical Runs and superseded Artifact bindings
are listed as omissions rather than copied into the prompt. The view is
contextual coordination state, not a new system-prompt authority.

Reassignment:

- checks the target member's role and capabilities;
- cancels the previous Runtime Task when still active;
- records a durable `TeamHandoff` with known state, artifacts and checkpoint;
- changes owner and returns the item to `ready`;
- queues a Handoff team message.

`TeamHandoff` is a typed continuation package. Besides the compatibility
`known_state` mapping it records confirmed facts, assumptions, decisions,
completed work, blockers and prior attempts through `DelegationKnownContext`.
It also binds the source Run, current input/output Artifact bindings, open
blocker IDs, accepted review IDs and Plan/Requirement revisions. Reassignment
therefore carries current artifacts rather than the WorkItem's historical
Artifact projection.

The historical handoff chain remains in Team State.

## Artifact validity

`WorkItemInputArtifactBinding` records the Artifact ID, digest and version
group used by an execution. This makes a test report explicitly refer to the
patch version that was tested instead of relying on a mutable WorkItem-level
Artifact list.

`WorkItemOutputArtifactBinding` records output role (`patch`, `report`,
`test_report`, and so on), digest, producing Run and supersession chain.
Publishing a newer output for the same role marks the earlier binding
non-current while preserving it for audit. `artifact_refs` remains a
compatibility projection; consumers making acceptance decisions should use
current typed bindings.

## Structured blockers

`WorkItemBlocker` separates "waiting" from a generic failure or chat message.
It persists the blocker kind, required continuation condition, wait kind,
resume token, deadline and Evidence. Resolving the last open blocker returns
the WorkItem to `ready` and records the next Run reason as `RECOVERY`.

## Stop policy and progress

`TeamStopPolicy` applies at team scope, independently of an individual child
Task's retry budget:

- wall-clock duration;
- known model/tool/environment cost;
- WorkItem and total Run counts;
- delegation depth;
- retries per WorkItem;
- rework and no-progress rounds.

The policy is evaluated before dispatching another Run and after state sync.
Exceeding it prevents new delegation and transitions the Team to `blocked`,
`failed` or `needs_user`. Completed work, blockers, the stop reasons and the
remaining execution history stay available.

## Plan and requirement revisions

`TeamRevision` records Plan and Requirement changes as append-only revisions.
`apply_plan_control_revision()`, `apply_plan_revision()` and
`apply_requirement_revision()` mark affected outputs non-current, supersede an
interrupted Run, retain historical Runs and Evidence, and return only affected
WorkItems to `ready`. Unaffected WorkItems remain valid. The next Run carries
the revision ID and requirement digest.

Membership changes are append-only `TeamMembershipRevision` records. When a
member leaves, active execution and review assignments are replaced or
escalated, governance roles require an explicit successor, and observers are
removed without receiving authority.

## Findings and conflicts

`TeamFinding` stores severity, claim, evidence and resolution state. High,
critical or explicitly blocking findings prevent completion. A blocking
finding also creates a `TeamConflict` and queues a conflict message for the
owner.

Open conflicts and blocking findings appear in
`TeamCompletionProjection.blockers`. Consequential conflicts can be escalated
to an authorized human target, which changes durable status and queues an A2A
escalation message.

## Acceptance lifecycle

All Work Items completed, no open conflicts and no blocking findings are still
not enough when the manifest declares an approver or acceptance evidence.
The Team lifecycle is explicit:

1. execution completion enters `ready_for_acceptance`;
2. authorized `accept_team()` records Evidence and enters `accepted`;
3. `reject_team_for_revision()` records `rejected_for_revision` until a new
   Plan or Requirement revision is applied;
4. `archive_team()` is allowed only after acceptance.

A Team never self-signs business acceptance, and archiving is not a synonym
for successful execution.

## Run authority and handoff responsibility chain

Every newly dispatched `WorkItemRun` carries an immutable
`WorkItemAuthoritySnapshot`. The snapshot binds the Team Manifest and
membership revisions to the role definition, ingress principal, stable Agent
subject, Run-scoped execution subject, Delegation/Capability/Credential grant
references, policy decisions and effective tool/MCP/network/filesystem/data
scopes. It stores IDs, digests and credential reference fingerprints only;
credential values are never copied into Team Store.

Policy changes may pause or stop active work, but do not rewrite an existing
Run snapshot. A retry or reassignment creates a new Run and therefore a new
snapshot. This keeps historical authority explainable without making current
policy decisions depend on stale state.

`TeamHandoff` carries the source `AuthorityBoundaryRef` and an explicit
`AuthorityIntersection`. Reassignment intersects source and target tool/MCP
scopes, invalidates task-scoped credential and Capability grants for reissue,
and requires `approve_authority_reassignment()` when an existing approval was
bound to a different execution subject. If a task-scoped Capability or
Credential Grant must be reissued, approval also requires the new grant
references; the next Run cannot dispatch with the old references.
Notification messages never widen authority; they reference WorkItem state and
Artifacts instead.

## Team trace and coordination metrics

Each Run has a `TeamTraceContext` containing the W3C trace context and stable
Team/root Task/WorkItem/Run/Session identifiers. Reassignment, retry, parallel
member work, recovery and A2A remote work use `TeamSpanLink`; only execution
with continuous context propagation uses parent/child spans. Assignment,
Handoff, Conflict and Escalation messages carry the relevant trace context.
Gateway correlation also carries Team, WorkItem, Task Run, authority digest
and authority boundary IDs when supplied by the Runtime Task metadata.

`TeamCoordinator.metrics()` derives duration, first-Run outcome,
reassignment/rework count, blocker/review/handoff waits, acceptance wait,
subteam join wait and known cost from durable Run/Message fields. Metric labels
are limited to Team/Agent/template/version, topology, role and low-cardinality
outcomes. WorkItem IDs, Run IDs and Trace IDs remain in traces and audit
records, not metric labels.

## A2A and cross-process messages

`TeamMessage` is a durable outbox/inbox record. Assignment, Handoff, Conflict,
Escalation and Result messages have stable deduplication keys.
`deliver_pending()` passes pending messages to a caller-supplied
`TeamMessageTransportPort`, then marks successful deliveries.

Messages carry `state_ref`, current `artifact_refs` and `revision_ids`.
Assignment, Handoff, Conflict and Escalation payloads contain event identifiers
and bounded event details, not a copy of mutable WorkItem state. A recipient
reads Team State and referenced Artifacts after receiving the notification.

Delivery itself is persistent. Each message records delivery status
(`pending`, `delivering`, `delivered`, `retry_wait` or `dead_letter`), attempt
count, structured transport receipt, next retry time, last error and
acknowledgement time. `TeamMessageTransportReceipt` distinguishes delivered,
duplicate, throttled, rejected and unknown outcomes. Server-directed
`retry_after`, queue depth and capacity are persisted so a caller does not
invent a backoff interval. The outbox commits an attempt before calling
transport, records success only after delivery or duplicate acknowledgement,
and marks explicit rejection as a dead letter. An ACK is not Task completion.

### A2A adapter

`A2ARemoteAgentTransport` maps standard A2A concepts explicitly:

| A2A | Krelcode |
|---|---|
| Agent Card | `RemoteAgentDescriptor` plus digest/signature/issuer/trust domain/expiry |
| `contextId` | `RemoteTaskBinding.context_id` |
| A2A Task ID | `remote_task_id` |
| RuntimeTask / WorkItemRun | `local_task_id` |
| A2A Artifact | content-addressed `ArtifactRef` |
| A2A Message/update | `RemoteTaskEvent` |

A2A Task and Message identities never become Team State directly. Trusted-card
mode requires a verified, unexpired Card before accepting the endpoint.

Remote update mode is negotiated from polling/streaming/push declarations.
`hybrid` falls back to polling after stream failure; every mode still calls
`inspect()` before treating a remote Task as terminal. Signed push callbacks
validate expiry, time window, HMAC signature and one-time nonce through a
replay-store port.

`CommunicationContract` records the selected S1-S4 semantics, order scope,
delivery/dedup guarantee, cursor mode, task/event/callback retention windows,
snapshot support and backpressure mode. Discovery returns the remote
contract; submission negotiates it with the caller preference and persists
the effective contract plus downgrade reasons in `RemoteTaskBinding`. The same
contract and negotiation are persisted in `TeamMemberRuntimeBinding`.

Remote submission may expose `submit_with_receipt()` and return a
`RemoteTaskSubmissionReceipt`. A rejected admission carries a structured
`TransportBackpressure` result instead of only a generic exception.
`RemoteTaskEventPage` also records the requested cursor, retained history
floor, `has_more` and `gap_status`; if the client's cursor crosses the retained
window, the page marks `snapshot_required` so the caller fetches authoritative
Task state rather than silently continuing from an incomplete event stream.

Channel-level backlog aging, per-session logical topics and fair-queue
governance remain intentionally deferred. They add value only for a hosted
multi-tenant deployment with measured channel cardinality and congestion; the
local coding-agent path continues to use task state, event journals and the
durable Team message outbox.

### Dynamic candidate routing

`TeamDynamicRouter` combines TeamMembers, A2A Card capabilities and gateway
AgentRoutes. A model-supplied `routing_proposal` can rank candidates, but it
cannot admit one that fails capability, health, tenant, Workspace, trust or
release constraints. The selected member, rejected candidates and proposal
influence are stored in `WorkItemRun.metadata.routing_decision`.

The transport can be backed by the existing A2A/remote-agent gateway, a local
process bridge or another connector. Team Store remains authoritative for
message history and retry state; the transport does not own team membership or
work status.

Messages may be visible to the whole Team, one WorkItem's participants, an
explicit participant set, or a registered `TeamInterface`. Interface scope
lists provider/consumer members and related WorkItems. Visibility never grants
execution, review or acceptance authority (`authority_effect` remains `none`).

## Artifact delivery and workspace boundary

`LocalTeamArtifactPublisher` copies only files under explicitly allowed
Workspace roots into the shared content-addressed Artifact Store. Team results
carry `artifact_id`, digest, size and media type, never a host absolute path as
the deliverable identity.

A local path outside the allowed roots is rejected. Empty personal Tool
allowlists are rejected by the personal workspace adapter. Workspace identity
does not replace Sandbox, Environment Contract or credential scoping.

### Team-bound Memory

`TeamContextView` narrows the existing `MemoryAccessGrant` with the current
Team and WorkItem. Memory tagged for another Team or WorkItem is filtered from
index/search results, while project-wide memory without a Team tag remains
available. This reuses the existing Memory revision, validation, expiry,
rejection and revalidation lifecycle rather than introducing a team-specific
memory database.

### MCP Tasks extension isolation

MCP remains a separate tool/resource governance plane. If an MCP server returns
an MCP Tasks-extension handle, `MCPTaskHandle` stores the server, tool,
protocol/session, tool-call and RuntimeTask IDs separately. It explicitly does
not claim to be an A2A Task, RuntimeTask or WorkItem. Callers map its updates to
the owning ToolInvocation or RuntimeTask.

## Boundaries

This layer reuses Workflow DAGs, Runtime Tasks, Environments, Delegation,
Acceptance, Gateway and A2A. It does not require a shared conversation, a
supervisor model or a second execution runtime. Final business acceptance
remains with the task owner or delegated approver.
