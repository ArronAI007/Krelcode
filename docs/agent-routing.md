# Agent route selection

Agent routing chooses a compatible execution entry; it does not judge the
business Outcome.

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

## Deferred plan registry

A stable plan registry and pinned plan-version selection are deferred until
Krelcode genuinely supports multiple working Harness implementations. Static
Agent routes remain the supported deployment model for now.
