# Workflow Execution Contract

Krelcode keeps two different concepts separate:

- `TaskWorkflowDefinition` classifies a task and supplies turn-scoped guidance.
- `PlanControl` is the executable DAG contract used by `LocalWorkflowRunner`.

The workflow runner does not implement another Agent runtime. Each business
node is submitted as a child `TaskSubmission` through the existing
`RuntimeTaskRuntimePort`.

## Dependency policies

`PlanNode.dependency_policy` controls incoming joins:

- `all_success`: every dependency must be `completed`.
- `all_terminal`: every dependency must be terminal and at least
  `min_successful_dependencies` must be completed.
- `any_success`: the earliest completed branch wins; deterministic Node ID
  ordering breaks timestamp ties. Other active branches become cancellation
  candidates and the winner is pinned in Node metadata.

`failed`, `cancelled` and `skipped` are terminal but not successful.
`waiting` and `blocked` are not terminal.

An `any_success` join records the selected branch, decision basis and cancelled
branches. Its metadata also records the winning checkpoint and output digest
references. Cancellation results retain Runtime Task ID, affected side effects,
compensation need and failure reason. Results arriving after the join decision
are stored as late-result audit events and never replace the pinned winner.

## Checkpoint reuse

Checkpoint reuse requires all of the following:

1. The binding belongs to the current Plan and Plan revision.
2. The current Node input digest matches the stored digest.
3. The referenced checkpoint exists and is safe to reuse.
4. The binding contains an output digest.
5. No side effect is pending, unknown or failed to compensate.

Unresolved side effects produce `query_side_effect`; the runner does not replay
the node. The authoritative resource query must resolve the effect first.

Reusable bindings are content-free: they store digests and references rather
than node input/output bodies or raw model responses.

## External effect identity

A non-replay-safe external tool can declare these values on
`ToolSideEffectContract`:

- `authoritative_system`;
- `authoritative_object_type`;
- `authoritative_query`;
- `operation_id_argument`;
- `operation_id_result_field`.

The operation ID is persisted before submission when supplied in the tool
arguments. A provider-returned ID can replace it when the call completes.
Recovery queries that identity before allowing continuation. Missing identity
or an inconclusive query blocks automatic replay and projects `request_user`.

External observations distinguish `queued`, `running`, `applied`,
`not_applied` and `unknown`. A queued or running operation is persisted as a
`WaitRecord` with its external reference, `poll_after`, optional deadline and
stable operation ID. The Wait executor polls the authoritative adapter while
the Task Environment can be released. A terminal observation resumes the same
Task instead of requiring the user to issue a new request.

## Optional Durable Tool lifecycle

Most tools remain one-shot:

```python
async def execute(args, ctx) -> ToolResult
```

A tool whose work outlives one response may additionally implement
`DurableTool`:

```text
start(args, ctx) -> DurableToolOperation
inspect(operation_id, ctx) -> DurableToolOperation
resume(operation_id, ctx) -> DurableToolOperation
cancel(operation_id, ctx) -> DurableToolOperation
```

The operation carries a stable ID, status, optional external object reference,
poll time, deadline and final `ToolResult`. The execution runtime records each
observed revision into Task events and the matching side-effect record before
continuing to poll. `read_file`, `grep` and other short tools do not implement
this interface.

Recovery compatibility fingerprints include the descriptor version, input and
output schemas, side-effect contract, authority fields and any MCP or
implementation metadata. A continuation captured with fingerprint schema 2
rejects a same-named tool whose semantics changed.

## Durable Session commits

A Session change may span a typed business document, a completed child Task,
parent Task progress and invalidated derived views. Krelcode first freezes the
write set in a Session Commit Envelope:

1. acquire the Session commit lock and allocate a monotonic
   `session_sequence`;
2. write `prepared` with Session, Task, component, revision and manifest data;
3. advance the envelope to `committing`;
4. execute one component and journal it as `completed`;
5. persist the cross-store Commit Record as `committed`, `aborted` or
   `needs_attention`;
6. adopt the result, publish Task notifications and mark the envelope
   `adopted`.

The order is durable and resumable, not an in-memory callback chain. If a
process exits after the document but before the parent Task event, the next
process reads `completed_components` and continues from the parent event. All
operations are idempotent: the document store retains applied patch IDs and
Task events use deterministic event IDs.

Session Task events written during this flow suppress their normal
notification. The committed envelope is persisted before
`publish_task_state()` adopts it, so observers cannot schedule from a child
event while the parent/document half is still provisional. A crash after the
commit fact but before envelope adoption causes at-least-once notification on
recovery; clients still deduplicate by Task/cursor.

`expected_revisions` rejects stale commits before work starts. A later revision
while only part of a commit has landed produces `needs_attention`; it is never
silently overwritten. This is a local, journaled transaction protocol across
store adapters. It does not claim a distributed database transaction across
remote systems; external side effects still require authoritative queries.

The public API is `AgentRuntime.commit_session_changes()` with a
`SessionCommitRequest`. Its components execute in this order when present:

- `business_document`;
- `task:<child-task-id>`;
- `task:<parent-task-id>`.

`AgentRuntime.recover_pending_commits()` resumes pending Session commits and
ordinary terminal state-pointer commits from the same journal.

## Optional Task phases

`RuntimeTask` and `RuntimeTaskState` may carry a
`TaskPhaseDescriptor`:

```text
kind, version, phase
status: pending | running | waiting | sleeping | completing | terminal
input, checkpoint, next_phase, wake_at
dependency_task_ids, join_policy, output
```

The runtime lifecycle remains `queued/running/waiting/...`; the phase descriptor
is the stable workflow entry point. A resumed executor can resolve
`TaskPhaseHandlerRegistry` by `(kind, version, phase)` and restart at the phase
entry rather than at an arbitrary instruction.

`phase.wake_at` participates in scheduling alongside `RuntimeTask.not_before`.
Workflow DAG dependencies and joins remain owned by `LocalWorkflowRunner`; the
phase descriptor does not duplicate that scheduler.

## Durable model and Tool invocations

When a model response contains Tool calls, Krelcode commits these facts in one
Task-phase event:

- the complete normalized model response;
- one `ToolInvocationRecord` per call, with stable invocation ID, arguments,
  descriptor version/digest and replay policy;
- the parent phase's dependency IDs and `all_terminal` join policy.

The original call stack is not required to rediscover that dispatch. A resumed
step loads the dispatch by Task, turn and step. Completed invocation results are
reused; read-only or side-effect-free calls can execute again. A side-effecting
call is replayed only when both its saved policy and current descriptor policy
are replay-safe. Other interrupted calls produce an `unknown` result and keep
the parent phase waiting rather than risking a duplicate external action.

Each completed invocation updates the durable dispatch and its result. The
result event's runtime state projection also carries the current side-effect
records, so Task progress cannot claim that all Tools finished while the side
effect is still unknown. Parent dependency IDs clear only when every invocation
has a non-unknown terminal result.

This is a lightweight invocation graph for ordinary calls. Long-running or
internally multi-stage tools still use DurableTool and its operation handle.

## Lossy progress writes

`LocalTaskRuntime.record_progress()` accepts only explicitly lossy event types
such as `task_progress`, `tool_progress` and `stream_progress`. Updates with the
same Task/type/key collapse to the latest value and flush after a bounded delay
or batch size.

A critical Task event flushes pending progress before it is committed, and a
Session commit flushes progress for all participating Tasks before freezing its
envelope. Progress events do not increment the semantic Task state sequence.
Task transitions, side effects, checkpoints, results, accepted input and model
responses cannot use this delayed path.

## Typed business documents

`BusinessDocument` is structured application state, separate from model
context and generic checkpoint projections. A schema declares:

- stable kind and current version;
- document owner and allowed writer principals;
- optional metadata.

Each document has a stable object ID, Session/Task references, a baseline and
an ordered patch log. Commits use generation compare-and-swap and require an
authorized actor. Field set/delete patches make normal updates incremental;
the baseline is compacted after a bounded patch count while applied patch IDs
remain available for crash replay.

Schema migrations run one version at a time on read and commit. Reopening a
document with an older baseline therefore produces the current shape without
rewriting the whole checkpoint. A checkpoint references the document ID,
schema version, generation and digest.

## Runtime execution and HITL

Every executable node receives:

- a stable child Task ID derived from run, Plan revision and Node ID;
- a stable idempotency key;
- parent/root Task IDs and workflow identity metadata;
- the existing acceptance, budget, Sandbox, retry and side-effect contracts
  supplied by the node submission factory.

`TemplateWorkflowSubmissionFactory` is the default integration helper: it
clones a parent `TaskSubmission`, keeps its identity, Session, budget and
Sandbox policy, replaces the goal with the Node objective, and narrows
acceptance criteria from the Node when present.

Runtime `waiting` states are projected to `PlanNodeStatus.WAITING` with the
existing `wait_id` and `approval_case_id` resolved from `WaitRecord`. Approval
resume remains owned by `LocalTaskRuntime`; it still rechecks identity,
delegation, request digest, grant lifetime, budget and pending waits.

`interrupted` and `paused` Runtime states map to `BLOCKED`, not normal waiting.

## Iteration and storage boundaries

The DAG remains acyclic. Future `ForEach` or quality loops must expand into
bounded child Tasks or child workflows with explicit iteration limits rather
than adding edges back into the parent graph. Approval rejection remains a new
Action or Plan revision.

`LocalWorkflowCheckpointBindingStore` and
`LocalWorkflowNodeExecutionStore` coordinate processes on one host. A
multi-host deployment must provide shared implementations of the corresponding
ports; these JSON files are not distributed workflow locks.

## 接入状态与下一步（设计待办）

`LocalWorkflowRunner` 与 `PlanScheduler` 已实现节点依赖汇合、检查点复用与副作用对账，
但**尚未接入默认 turn / bootstrap 装配**（目前只有 `runtime/execution/__init__.py`
导出与测试使用）。因此默认会话里 `planner_executor` 计划仍由模型按 `update_plan`
内容自行推进，`PlanNode.runtime_task_id` / `checkpoint_id` 的写回只发生在显式调用
`LocalWorkflowRunner.run_once()` 时。

接入前需要先解决三点（现已有显式入口）：

1. **计划跨 turn 持久化**：`update_plan` 会把 `PlanControl` 同步到基础
   `tool_context`，后续回合保留计划与模式，并随检查点 continuation 捕获/恢复；
   `SessionTaskUpdate.plan_control` 可在提交事件里反查计划快照。
2. **显式调度入口**：`AgentRuntime.dispatch_plan_workflow()` 已接入
   `LocalPlanWorkflowDispatcher`（bootstrap `core_execution` 注入）
   → `LocalWorkflowRunner.run_once`；节点 turn 通过串行锁复用同一 turn host，
   `PlanNode.runtime_task_id/checkpoint_id` 由执行记录回写，完成节点带
   `runtime-task:` / `workflow-checkpoint:` 证据引用。
3. **自动触发与审批（已接入）**：父 turn 正常完成后，
   `AgentRuntime._schedule_auto_plan_workflow` 会为 `planner_executor` 计划或
   已批准的 `plan_mode` 计划自动推进就绪节点（循环最多 16 轮、逐节点等待）；
   `/plan approve` 在已注入 workflow driver 且有就绪节点时直接交给
   `AgentRuntime.schedule_plan_workflow()`（不再发 `approved_plan` 模型回合），
   否则回退旧提示回合。`plan_mode` 未批准（`approval=pending`）时不会自动执行。
   自动推进中单个节点等待/失败只记录 `last_workflow_error`，下一轮 reconcile 仍按
   分支策略（如 `any_success`）继续。nodes 在注入了 subagent manager 时按需走
   inline 子代理（独立 `AgentLoop`/history）：`parallel_group` 节点真并发执行；
   `node.metadata["definition"]` 或 `owner="subagent:<definition>"` 可显式指定
   子代理角色（默认 general-purpose）；`PlanNode.context_isolation` 可取
   `inherit`（默认，共享 turn host 串行锁）或 `isolated`（必须走 inline
   子代理，未注入 subagent manager 时节点 fail-closed）；`parallel_group`
   节点隐含 isolated；其余节点仍经串行锁复用 turn host。节点级执行约束
   `max_attempts`（>1 自动 `retry_on_failure`）、`timeout_seconds`
   （写 `deadline_at`）、`max_steps` / `max_tokens`（覆盖任务预算）在
   `_bind_submission` 写入 `RuntimeTask` / `RuntimeRetryPolicy`。
   节点可声明 `write_paths`：同一 `parallel_group` 内重叠在 `PlanControl`
   构造期拒绝；运行期候选节点与已激活（submitted/running/waiting）节点
   写路径重叠时延后到下一轮（计数 `krelcode.workflow.write_conflicts`）。
   拓扑约定：工作流节点任务不再把 `parent_task_id/root_task_id` 伪装成
   `run_id`（`business_task_id=<run_id>:<node>`、`metadata.workflow_run_id`
   保留归属），因此快照的 `children_pending` 只统计真实父子任务；inline 子代理
   不向全局编排上限申领子代理槽，避免总上限受限时与节点任务互相等待。
   计划修订（revision 变化）后，下一轮 `run_once` 会取消旧 revision 的在飞
   runtime 任务并把旧 execution 标为 `CANCELLED`（带
   `meta.stale_plan_revision/stale_revision_cleanup`），避免孤儿任务。
   `RuntimeSnapshot.plan`（SCHEMA v6）投影当前 Plan DAG：mode/revision/approval
   与每个节点的 id/status/owner/parallel_group/runtime_task_id/depends_on
   （不含 objective 正文），`/status` 展示前 8 个节点。
