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

## Ownership and reassignment

Each `TeamWorkItem` persists owner, Runtime Task ID, attempts, result and
Artifact/Evidence references. Reassignment:

- checks the target member's role and capabilities;
- cancels the previous Runtime Task when still active;
- records a durable `TeamHandoff` with known state, artifacts and checkpoint;
- changes owner and returns the item to `ready`;
- queues a Handoff team message.

The historical handoff chain remains in Team State.

## Findings and conflicts

`TeamFinding` stores severity, claim, evidence and resolution state. High,
critical or explicitly blocking findings prevent completion. A blocking
finding also creates a `TeamConflict` and queues a conflict message for the
owner.

Open conflicts and blocking findings appear in
`TeamCompletionProjection.blockers`. Consequential conflicts can be escalated
to an authorized human target, which changes durable status and queues an A2A
escalation message.

## Acceptance

All Work Items completed, no open conflicts and no blocking findings are still
not enough when the manifest declares an approver or acceptance evidence.
`accept_team()` additionally checks the authorized actor and records acceptance
evidence. A Team never self-signs business acceptance.

## A2A and cross-process messages

`TeamMessage` is a durable outbox/inbox record. Assignment, Handoff, Conflict,
Escalation and Result messages have stable deduplication keys.
`deliver_pending()` passes pending messages to a caller-supplied
`TeamMessageTransportPort`, then marks successful deliveries.

The transport can be backed by the existing A2A/remote-agent gateway, a local
process bridge or another connector. Team Store remains authoritative for
message history and retry state; the transport does not own team membership or
work status.

## Boundaries

This layer reuses Workflow DAGs, Runtime Tasks, Environments, Delegation,
Acceptance, Gateway and A2A. It does not require a shared conversation, a
supervisor model or a second execution runtime. Final business acceptance
remains with the task owner or delegated approver.
