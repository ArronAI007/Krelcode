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

## Recovery action projection

Task state, attachments and AG-UI recovery snapshots expose one stable
`recovery_action` projection. Its action is one of:

- `reuse_completed`: committed work must be reused;
- `wait`: a durable wait, storage outage or budget gate must clear first;
- `resume`: an interrupted or paused Task can resume from its checkpoint;
- `start_unexecuted`: an effect is known not to have run and may start;
- `verify_external_state`: external submission is uncertain and the
  authoritative object must be queried before replay;
- `wait` also covers authoritative external operations that are queued or
  running and are attached to a durable `WaitRecord`;
- `request_user`: no safe automatic action is available;
- `compensate`, `fail` or `cancelled` for terminal/manual cases.

The projection includes per-effect decisions. A pending or unknown effect with
a stable external system, object ID and query is verifiable. The same effect
without those facts fails closed to `request_user`.

External observations with `queued` or `running` state are not terminal. They
remain pending with `poll_after` and optional deadline metadata; the wait
executor polls the authoritative adapter and resumes the Task only after it
returns `applied` or `not_applied`.

## Task, Session, Connection and Process

These are separate lifetimes:

- A Task has stable identity and durable Runtime state.
- A Session supplies conversation ownership and context.
- A Connection only observes Task events from a cursor.
- A Process executes one assigned lease and may exit.

Reconnecting with the same Session uses the Task ID and event cursor directly.
Continuing the same Task from another Session requires an explicit, authorized
`TaskSessionBinding`. `LocalTaskSessionBindingStore` persists that binding under
the Runtime state directory and verifies task, Session, principal, tenant,
checkpoint, Workspace and Environment scope.

## Durable commit journal

Cross-store changes are observable through their durable transaction ID and
status:

- Session Envelope: a monotonic per-Session sequence plus
  `prepared/committing/committed/adopted` imposes an explicit adoption
  boundary;
- cross-store `prepared`: intent, Session/Task identity, expected revisions and component
  manifests are durable, but execution has not started;
- `adopting`: all atomic components are accepted; durable view invalidation is
  still pending and recovery reruns it before `committed`;
- `committing`: at least one component may have landed; recovery reads
  `completed_components` and resumes only the remaining components;
- `committed`: every atomic component and required invalidation completed;
- `aborted`: compensation completed;
- `needs_attention`: revisions conflicted, an operation failed without
  compensation, or required invalidation authority is unavailable.

The Envelope status is separate from the cross-store Commit Record. A committed
Envelope may still need recovery adoption after a crash. Session Task
notifications are suppressed until adoption.

A `needs_attention` record is an audit fact, not something the next process may
guess through. Operators can inspect the component manifests and decide whether
to confirm, compensate or retry under a new expected revision.

The journal is stored under the Runtime state directory and uses atomic file
replacement. It coordinates one host. A multi-host deployment needs a shared
store implementation with the same revision and fencing guarantees.

## Execution facts and Attempt spans

`ToolCallCompleted.execution` carries the runtime, terminal status, start/end
time, duration, environment identity, side-effect observation, artifact
references and evidence digest. These facts remain available when prompt and
Tool body capture is disabled.

Every physical Gateway model attempt is projected as
`llm_attempt_completed`. Its `call_id` and `attempt_id` are the same values
written to `GatewayAttemptMetrics` and the model cost ledger. Attempt spans
retain provider/model, route, TTFT, Token categories, usage source, settlement
status and failure classification.

Event envelopes keep `source_timestamp` and `observed_at` separately.
Imported or delayed events can therefore be distinguished from native
EventBus observations without treating projection time as execution time.

Resumed checkpoints persist the previous `trace_id/span_id` and restore it as
a `resumed_from` Trace Link. This follows the existing Team Span Link model:
the new active execution is a new Trace rather than an unbounded continuation
of the prior process.

`build_semantic_trace()` turns persisted event envelopes into the canonical
`ENTRY / AGENT / WORKFLOW / STEP / LLM / RETRIEVAL / MEMORY / TOOL /
GUARDRAIL / COMPACTION / HITL / INTERRUPT` hierarchy. Tool execution windows
use real execution timestamps, sub-Agent feeds are attached to their dispatch
Tool, and model-generated compaction summaries are nested under COMPACTION.

## Coarse model phases

Model attempts persist only meaningful recovery boundaries:

- `request_prepared`, with a request digest after context and routing are fixed;
- `response_committed`, with the complete normalized response and usage;
- `failed`, with the error and recovery hint.

Each model phase also records an attempt number. Re-entering the same
`request_prepared` phase is bounded by `max_model_phase_restarts`; reaching the
limit raises a durable task failure instead of restarting the same broken
request forever.

These records deliberately omit token deltas, thinking deltas and partial
stream buffers. Retrying an interrupted provider request is cheaper and safer
than reconstructing half an inference. Once a response is committed, the next
model/Tool phase can reuse it without replaying the provider call.

Lossy progress events may be coalesced by `task/type/key`. They never advance
the semantic Task state sequence and are flushed before a critical Task event
or Session commit. Missing unflushed progress is an allowed loss; missing
final results, side effects or phase transitions are not.

Tool dispatch is observable as `model_phase` plus
`tool_invocation_result` Task events. The former carries the model response and
all invocation intents; the latter carries one result and the recomputed
`all_terminal` state.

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

Persistent quota reservations and routing affinity are not implemented
because the current deployment mode is a single in-process Gateway. They
should be added only when a multi-instance Gateway deployment requires shared
admission or affinity state.

The local Task/Session binding file coordinates one host. A multi-host
deployment must provide a shared implementation with the same authorization
and compare-and-swap guarantees.
