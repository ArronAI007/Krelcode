# Task observability and cost attribution

## Authoritative join

Task-level success, rework and cost metrics join Gateway attempts,
`BusinessOutcome` records and Runtime state by `task_id` only.

`trace_id` remains useful for tracing one request chain, but trace-only
attempts, outcomes and stream records are reported as diagnostic counts.
They never contribute to accepted-task rates or accepted-task cost.

## Gateway and Runtime metrics

`AgentGateway.runtime_metrics()` joins the Gateway correlation retained for a
submitted task with authoritative Runtime state and task events. The snapshot
reports:

- active, queued, waiting, paused, retrying, completed and failed tasks;
- active and expired Runtime leases;
- total attempts and tasks with more than one attempt;
- waiting and retry state transitions;
- `LoopPhaseChanged`, `ToolCallStarted` and `RunStarted` event counts;
- long-waiting tasks and current accumulated wait time.

The Gateway retains no business state. Runtime remains authoritative for
checkpoints, recovery decisions, side effects and final status.
`runtime_metrics(event_limit=...)` reports tasks whose event window reached
the requested limit, so truncated event scans remain visible.

## Task cost report

`build_task_cost_report()` produces a read-only report covering:

- model Gateway attempts;
- MCP calls;
- local tool execution;
- Environment usage.

The report distinguishes known cost from missing cost. `complete = true`
requires a known record for every component. Unknown attempts and sources are
listed, and known partial cost is never presented as total Task cost.

## Deferred work

`TaskSessionLink` is not implemented because current Krelcode execution does
not yet require one Task to resume across multiple Sessions.

Persistent quota reservations and routing affinity are not implemented
because the current deployment mode is a single in-process Gateway. They
should be added only when a multi-instance Gateway deployment requires shared
admission or affinity state.
