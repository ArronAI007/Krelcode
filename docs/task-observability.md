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

`build_task_cost_summary()` joins the independent ledgers without creating a
new physical cost store. It adds Storage, Index, Network, Human Review and
Compensation components, plus TaskLedger recovery cost and approval wait.
`retry_cost_usd` is an overlay and is not added again to the total. Missing
metering remains unknown and keeps `complete=false`.

## Outcome admission and evaluation provenance

Business Outcomes distinguish diagnostic, release-gate, cost-acceptance and
business-acceptance use contexts. Only admitted Outcomes may feed
accepted-task cost or release gates. Manual and non-diagnostic Outcomes require
an authority grant; non-manual diagnostic records remain candidates.

Production evaluation reports carry evaluator identity, method version,
dataset digest, sample coverage and Trace gap counts. Evaluation remains
diagnostic evidence and cannot directly create an accepted Outcome.

## Workflow metrics and progress

Workflow metrics cover Join decisions, branch cancellation, late results,
Checkpoint reuse/reexecute/query decisions and node duration. Node and Task IDs
remain in audit events rather than metric labels.

Cross-turn no-progress detection combines consecutive Turns without new facts,
repeated Tool signatures, retry pressure and cumulative cost slope. A stalled
task recommends `pause_and_checkpoint` instead of waiting until budget reaches
zero.

## Deferred work

`TaskSessionLink` is not implemented because current Krelcode execution does
not yet require one Task to resume across multiple Sessions.

Persistent quota reservations and routing affinity are not implemented
because the current deployment mode is a single in-process Gateway. They
should be added only when a multi-instance Gateway deployment requires shared
admission or affinity state.
