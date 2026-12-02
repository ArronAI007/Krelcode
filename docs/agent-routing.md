# Agent route selection

Agent routing chooses a compatible execution entry; it does not judge the
business Outcome.

## Dynamic candidate discovery

`TeamDynamicRouter` merges candidates from TeamMember declarations, A2A Agent
Cards and gateway AgentRoutes. Model output may provide
`TeamRoutingProposal.candidate_member_ids` as an untrusted ranking hint.
Deterministic eligibility runs first, so a proposal cannot admit a candidate
that fails capability, health, tenant, Workspace, trust or release checks.
Invalid proposed members remain visible as rejection reasons. The selected
member and decision are persisted in the owning WorkItem Run.

## Route requirements

Each `AgentRoute` may declare:

- capability tags;
- a version checked against a comma-separated requirement such as
  `>=1.2,<2.0`;
- required environment tags;
- supported Workspace IDs;
- health (`healthy`, `degraded`, `unavailable` or `unknown`);
- route priority;
- an explicit fallback route list.

`AgentGatewayRequest` can provide required capabilities, environment tags, a
version range and a Workspace ID. The Gateway resolves a Workspace from the
request, Gateway context, or the durable Session affinity store.

## Selection order

1. Build the candidate set from the requested route or agent definition.
2. Reject unavailable/unknown health, missing capabilities and missing
   environment requirements.
3. Apply tenant and Gateway agent authorization.
4. Check Workspace affinity.
5. Check route version compatibility.
6. Sort deterministically by explicit preference, health, route priority,
   version and stable route name.

If no route survives, the result is rejected with a structured candidate list
and rejection reasons. A different route is considered a fallback only when it
appears in the selected route's explicit `fallback_routes`.

## Remote Agent waiting

Remote `waiting`, `input_required` and `paused` states have a provider-neutral
projection to Runtime `WAITING`, `WAITING` with a user-input condition, and
`PAUSED`. `RemoteAgentTaskExecutor` reports state changes through an optional
observer and exposes the last projection. Runtime remains responsible for
persisting and applying state transitions.

## Release canary routing

The selected canary batch must be supplied through authenticated Gateway
context. Caller request metadata cannot choose a canary batch or override the
assignment key.

The assignment key is derived from authenticated principal and scope plus the
stable Task ID first, then Session ID, then Request ID. It is hashed before
bucketing, so a Task keeps the same assignment across Turns and Sessions and a
caller cannot search buckets by changing a routing-key field.

An `AgentRoute` used for canary traffic must carry the complete runtime,
Prompt, Policy and Release Batch identity. A batch label without the full
`HarnessReleaseIdentity` is rejected.

## Adaptive endpoint ordering

Adaptive endpoint ordering may reorder only providers already admitted by the
published route and explicit fallback chain. It cannot add a model, region,
tool scope or budget scope. Endpoint decisions remain non-pooled until a real
multi-endpoint implementation is configured.

Model evaluation scores remain diagnostic inputs. Business Outcomes are the
authoritative release gate, and missing Outcomes produce conditional or
insufficient-evidence decisions rather than an automatic release.

## Dependency failure and rollback

Dependency failure policy is selected per dependency and task risk. Policy,
authentication, strict quota, approval and high-risk audit dependencies fail
closed. Observability and metric export failures may continue with an explicit
coverage gap; derived views must fall back to authoritative reads.

`ReleaseRollbackOrchestrator` first stops new assignments, then cancels, pauses
or drains affected tasks according to policy. Its report keeps configuration
rollback separate from business rollback and lists running tasks, committed or
unknown side effects, unavailable per-task budget state and targets that have
not confirmed the restored release.

Propagation summaries remain local in the single-process implementation.
Desired/effective version confirmation is retained as a contract for future
multi-instance deployment.

## Deferred plan registry

A stable plan registry and pinned plan-version selection are deferred until
Krelcode genuinely supports multiple working Harness implementations. Static
Agent routes remain the supported deployment model for now.
