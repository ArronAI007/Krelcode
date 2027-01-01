"""Session history restoration with full context-checkpoint support."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, cast

from krelcode.decision.agent.prompt.fragments import PromptSnapshot, refresh_registry_snapshot, skills_fragment
from krelcode.decision.agent.context.context_checkpoint_ports import CheckpointLoopPort
from krelcode.decision.agent.prompt.prompt_snapshot_ports import PromptSnapshotHostPort
from krelcode.decision.agent.prompts import build_system_prompt
from krelcode.decision.agent.prompt.cyber_risk import prepend_cyber_risk_prompt
from krelcode.core.codec import history_from_dicts, history_to_dicts
from krelcode.core.messages import Message, repair_history
from krelcode.decision.agent.context.context_checkpoint import restore_context_checkpoint
from .entry_store import load_history_projection
from .recorder import (
    load_branch_summaries,
    load_history_report,
    load_latest_context_checkpoint_id,
)


def refresh_skill_system_prompt(loop: CheckpointLoopPort) -> None:
    """热重载/恢复会话后，只替换受影响的 catalog attachment。"""
    services = loop.services
    manager = services.extensions.skills
    try:
        attachment_store = loop.context_attachments
    except AttributeError:
        attachment_store = None
    if attachment_store is not None:
        # The main loop has one owner for the Skill catalogue: the
        # SKILL_CATALOG_DELTA attachment.  Keeping a second copy in the
        # PromptFragmentRegistry would duplicate the index after every reload.
        loop.sync_context_attachments(
            include_environment=False,
            include_catalogs=True,
            include_mcp=False,
            include_reminders=False,
        )
        registry = services.prompt.registry
        if registry is not None and registry.remove("skills:index"):
            # Clean up snapshots produced by older versions.
            refresh_registry_snapshot(
                cast(PromptSnapshotHostPort[PromptSnapshot, Any], loop))
        return
    # Compatibility for third-party loops without an attachment store.
    registry = services.prompt.registry
    if registry is not None:
        if manager is not None:
            fragment = skills_fragment(manager.prompt_index())
            if fragment is None:
                registry.remove("skills:index")
            else:
                registry.upsert(fragment)
        refresh_registry_snapshot(
            cast(PromptSnapshotHostPort[PromptSnapshot, Any], loop))
        return
    # 兼容手工构造的旧 AgentLoop（没有 PromptFragmentRegistry）。
    if manager is None:
        return
    prompt = manager.apply_to_prompt(loop.skill_base_prompt)
    if loop.history and loop.history[0].role == "system":
        loop.history[0].content = prompt
    elif not loop.history:
        loop.history.append(Message.system(prompt))


def restore_session(
    loop: CheckpointLoopPort,
    path: Path,
    log: Callable[[str], None] = print,
) -> bool:
    """Restore history and the latest full-context checkpoint when available.

    A legacy session without ContextCheckpoint still restores its last history
    snapshot. A checkpointed session additionally restores compact state,
    Working Context, task-filtered memory and file-integrity evidence. Git,
    tree and rules are always re-read from the current workspace.
    """
    path = Path(path)
    if not path.is_file():
        log(f"（会话文件不存在: {path}）")
        return False

    services = loop.services
    store = services.context.checkpoint
    checkpoint = None
    if store is not None:
        checkpoint_id = load_latest_context_checkpoint_id(path)
        if checkpoint_id:
            checkpoint = store.load(checkpoint_id)
        if checkpoint is None:
            checkpoint = store.latest_for_session(path.stem)

    # 真相优先：entry 事实流投影 > history 快照（C-3.2）。
    projected, projection_stats = load_history_projection(path)
    if projected:
        history = list(projected)
        # 投影同样要过协议修复：崩溃可能留下 assistant(tool_calls) 而无配对结果，
        # 直接把投影交给 provider 会让"崩溃后首个请求 400"回归（003 FR-058）。
        repair = repair_history(history)
    else:
        history, repair = load_history_report(path)
    # 旧格式（只有快照）：**不改源文件**（resume 必须保持源会话只读）。
    # 迁移发生在写入侧：新分支首次 flush 时由 recorder 追加 entry。
    if projection_stats.get("skipped"):
        log(
            f"（会话文件有 {projection_stats['skipped']} 行无法解析，已跳过）")
    if projection_stats.get("broken"):
        log(
            f"（会话链条断裂 {projection_stats['broken']} 处：父条目缺失，"
            "历史按可达祖先链重建）")
    if repair.repaired:
        dropped = repair.dropped_tool_calls + repair.dropped_tool_results
        # 记在服务上：restore 发生在 recorder 建立之前，而源会话必须只读，
        # 所以 repair 条目由 setup_session 在新分支文件里补写（T034）。
        services.session.pending_repair_dropped = dropped
        log(
            "（已修复被中断的上一轮："
            + "；".join(repair.detail)
            + "）")
    memory_store = services.session.memory
    if checkpoint is not None:
        if memory_store is not None:
            # Retrieval must see the source session's scoped memory before the
            # resumed copy-on-write branch receives a new session id.
            memory_store.bind_session(path.stem)
        result = restore_context_checkpoint(
            loop,
            checkpoint,
            context_store=services.context.checkpoint,
            memory_store=memory_store,
            history_override=checkpoint.history or history,
        )
        refresh_skill_system_prompt(loop)
        stale = result.integrity.stale
        if stale:
            log(
                "（文件状态已变化，旧上下文事实已失效: "
                + ", ".join(stale[:6])
                + ("…" if len(stale) > 6 else "")
                + "）")
        _restore_branch_summaries(loop, path)
        log(
            f"（已恢复会话 {path}：{result.history_messages} 条消息"
            f" · context {result.checkpoint_id}"
            f" · compact {result.compact_checkpoint_id or '无'}"
            f" · working {result.working_context_entries} 条）")
        return True

    if not history:
        log(f"（会话 {path} 中没有历史快照）")
        return False
    if history[0].role != "system":
        history.insert(0, Message.system(prepend_cyber_risk_prompt(
            build_system_prompt(
                profile=str(loop.prompt_profile_config or "auto"),
                provider=services.core.llm,
                model=getattr(services.core.llm, "model", ""),
            ))))
    loop.history = history
    loop.pending_context_refresh = True
    loop.rebuild_working_context()
    _refresh_now_if_possible(loop)
    refresh_skill_system_prompt(loop)
    _restore_branch_summaries(loop, path)
    log(f"（已恢复会话 {path}，共 {len(history)} 条消息；旧格式无 ContextCheckpoint）")
    return True


def _restore_branch_summaries(loop: CheckpointLoopPort, path: Path) -> None:
    for summary in load_branch_summaries(path):
        loop.add_runtime_context([summary], source="branch_summary")


def _refresh_now_if_possible(loop: CheckpointLoopPort) -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        try:
            asyncio.run(loop.refresh_workspace_context())
        except Exception:
            loop.pending_context_refresh = True
    else:
        loop.pending_context_refresh = True


__all__ = ["refresh_skill_system_prompt", "restore_session"]


# -- Time travel report, deterministic replay and fork planning -----------------------

def _tt_apply_history(record: Mapping[str, Any], history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    reset = record.get("history_reset")
    if isinstance(reset, list):
        return [dict(item) for item in reset if isinstance(item, Mapping)]
    added = record.get("history_added")
    if isinstance(added, list):
        history.extend(dict(item) for item in added if isinstance(item, Mapping))
    return history


def _tt_effect_decision(record: Mapping[str, Any]) -> dict[str, Any]:
    from .session_files import _SAFE_TOOLS, _tt_digest
    execution = record.get("execution")
    execution_map = execution if isinstance(execution, Mapping) else {}
    tool_name = str(record.get("tool_name") or "")
    status = str(
        execution_map.get("side_effect_status")
        or execution_map.get("side_effect")
        or record.get("side_effect_status") or "").lower()
    observed = bool(execution_map.get("side_effect_observed"))
    idem = str(
        execution_map.get("idempotency_key")
        or execution_map.get("business_idempotency_key")
        or record.get("idempotency_key") or "")
    action_id = str(execution_map.get("action_id") or "")
    evidence = str(execution_map.get("evidence_digest") or "")
    base = {
        "sequence": record.get("_sequence"),
        "tool_call_id": str(record.get("tool_call_id") or ""),
        "tool_name": tool_name,
        "is_error": bool(record.get("is_error")),
        "side_effect_status": status,
        "side_effect_observed": observed,
        "idempotency_key": idem,
        "result_digest": str(record.get("content_digest") or ""),
    }
    if "unknown" in status or status == "uncertain":
        return {**base, "action": "manual_review", "reason": "side_effect_unknown",
                "reconciliation": {"requires_authoritative_query": True}}
    if tool_name in _SAFE_TOOLS and not observed:
        return {**base, "action": "replay_recorded", "reason": "read_only_tool"}
    if idem:
        return {**base, "action": "reconcile", "reason": "idempotency_key_reuse",
                "reconciliation": {"strategy": "idempotency_key",
                                   "key": idem, "safe_to_retry": True}}
    if observed or status in {"committed", "completed", "applied", "pending"}:
        return {**base, "action": "reconcile", "reason": "side_effect_requires_receipt",
                "reconciliation": {"strategy": "recorded_execution_evidence",
                                   "action_id": action_id,
                                   "evidence_digest": evidence or _tt_digest(base),
                                   "requires_authoritative_query": True,
                                   "safe_to_retry": False}}
    if tool_name in {"write_file", "edit_file", "run_command", "shell", "write"}:
        return {**base, "action": "reconcile", "reason": "write_tool_requires_receipt",
                "reconciliation": {"strategy": "recorded_execution_evidence",
                                   "action_id": action_id, "safe_to_retry": False,
                                   "requires_authoritative_query": True}}
    return {**base, "action": "replay_recorded", "reason": "no_side_effect_observed"}


def _tt_history_tail(history: Sequence[Mapping[str, Any]], limit: int = 6) -> list[dict[str, Any]]:
    tail: list[dict[str, object]] = []
    for message in history[-limit:]:
        content = str(message.get("content") or "")
        tool_calls = message.get("tool_calls")
        calls = [
            str(dict(item).get("name") or "")
            for item in tool_calls
            if isinstance(item, Mapping)
        ] if isinstance(tool_calls, list) else []
        tail.append({
            "role": str(message.get("role") or ""),
            "preview": content[:500],
            "chars": len(content),
            "tool_calls": calls,
        })
    return tail


def _tt_state_digest(state: Mapping[str, Any], history_digest: str) -> str:
    from .session_files import _tt_digest
    projection = {
        "history_digest": history_digest,
        "turn_id": state.get("turn_id", ""),
        "step": state.get("step", 0),
        "run_status": state.get("run_status", "idle"),
        "active_tools": state.get("active_tools", {}),
        "completed_tool_ids": [
            item.get("tool_call_id") for item in state.get("completed_tools", [])
            if isinstance(item, Mapping)
        ],
        "pending_approvals": state.get("pending_approvals", {}),
        "decisions": state.get("decisions", []),
        "memory_ops": state.get("memory_ops", []),
        "compactions": state.get("compactions", []),
        "plan": state.get("plan", {}),
        "files_touched": state.get("files_touched", []),
        "model_outputs": [
            item.get("output_digest") for item in state.get("model_outputs", [])
            if isinstance(item, Mapping)
        ],
    }
    return _tt_digest(projection)


def _tt_label(record: Mapping[str, Any]) -> str:
    typ = str(record.get("type") or "")
    if typ == "run_started":
        return f"user: {str(record.get('user_input') or '')[:80]}"
    if typ == "llm_response":
        return f"model {record.get('model') or 'model'} · {record.get('output_digest', '')[:12]}"
    if typ == "tool_call":
        return f"tool call {record.get('tool_name') or record.get('tool_call_id') or ''}"
    if typ == "tool_result":
        flag = "error" if record.get("is_error") else "ok"
        return f"tool result {record.get('tool_name') or record.get('tool_call_id') or ''} · {flag}"
    if typ == "compaction":
        return f"compact {record.get('before_tokens', 0)}→{record.get('after_tokens', 0)} tokens"
    if typ == "approval_requested":
        return f"approval requested · {record.get('tool_name') or record.get('request_id') or ''}"
    if typ == "approval_resolved":
        return f"approval resolved · {record.get('decision') or 'answered'}"
    if typ == "memory":
        return f"memory {record.get('action') or record.get('memory_event') or ''}"
    if typ == "security_decision":
        return "security decision"
    if typ == "guardrail":
        return f"guardrail {record.get('guardrail_type') or ''}"
    if typ == "plan_updated":
        return f"plan · {len(record.get('items') or ())} items"
    if typ == "loop_phase":
        return f"phase {record.get('phase') or ''}"
    if typ == "step_started":
        return f"step {record.get('step', 0)} started"
    if typ in {"run_finished", "run_failed", "run_cancelled"}:
        return str(record.get("status") or typ)
    return typ


def _tt_timeline_kind(typ: str) -> str:
    if typ in {"run_started", "step_started", "loop_phase"}:
        return "lifecycle"
    if typ in {"llm_response", "llm_attempt"}:
        return "model"
    if typ in {"tool_call", "tool_result"}:
        return "tool"
    if typ.startswith("approval"):
        return "hitl"
    if typ in {"security_decision", "guardrail"}:
        return "guardrail"
    if typ == "memory":
        return "memory"
    if typ == "retrieval":
        return "retrieval"
    if typ in {"compaction", "context_checkpoint"}:
        return "compaction"
    if typ == "plan_updated":
        return "plan"
    return "lifecycle"


def _fold_time_travel(
    records: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    from .session_files import _TIMELINE_TYPES, _tt_digest
    history: list[dict[str, Any]] = []
    state: dict[str, Any] = {
        "turn_id": "", "step": 0, "run_status": "idle",
        "active_tools": {}, "completed_tools": [], "pending_approvals": {},
        "decisions": [], "memory_ops": [], "compactions": [], "plan": {},
        "files_touched": [], "model_outputs": [], "last_user_input": "",
    }
    timeline: list[dict[str, Any]] = []
    mismatches: list[dict[str, Any]] = []
    side_effects: list[dict[str, Any]] = []
    verified = 0
    checked = 0
    for index, raw in enumerate(records):
        record = dict(raw)
        typ = str(record.get("type") or "")
        history = _tt_apply_history(record, history)
        history_digest = _tt_digest(history)
        expected = str(record.get("history_digest") or "")
        if expected:
            checked += 1
            if expected == history_digest:
                verified += 1
            else:
                mismatches.append({
                    "sequence": record.get("_sequence"),
                    "type": typ,
                    "expected_history_digest": expected,
                    "actual_history_digest": history_digest,
                })
        status = "ok"
        if typ == "run_started":
            state["run_status"] = "running"
            state["turn_id"] = str(record.get("turn_id") or "")
            state["step"] = 0
            state["last_user_input"] = str(record.get("user_input") or "")
        elif typ == "step_started":
            state["step"] = int(record.get("step") or 0)
        elif typ == "loop_phase":
            state["step"] = int(record.get("step") or state.get("step", 0))
            status = str(record.get("phase") or "ok")
        elif typ == "llm_response":
            state["step"] = int(record.get("step") or state.get("step", 0))
            outputs = list(state["model_outputs"])
            outputs.append({
                "sequence": record.get("_sequence"),
                "call_id": record.get("call_id", ""),
                "model": record.get("model", ""),
                "provider": record.get("provider", ""),
                "output_digest": record.get("output_digest", ""),
                "usage": dict(record.get("usage") or {})
                if isinstance(record.get("usage"), Mapping) else {},
            })
            state["model_outputs"] = outputs
            status = "ok"
        elif typ == "llm_attempt":
            status = str(record.get("outcome") or "attempt")
        elif typ == "tool_call":
            call_id = str(record.get("tool_call_id") or "")
            active = dict(state["active_tools"])
            active[call_id] = {
                "tool_name": str(record.get("tool_name") or ""),
                "arguments_digest": str(record.get("arguments_digest") or ""),
                "sequence": record.get("_sequence"),
            }
            state["active_tools"] = active
            args = record.get("arguments")
            if isinstance(args, Mapping):
                for key in ("path", "file_path", "target"):
                    value = args.get(key)
                    if isinstance(value, str) and value:
                        touched = list(state["files_touched"])
                        if value not in touched:
                            touched.append(value)
                        state["files_touched"] = touched
            status = "running"
        elif typ == "tool_result":
            call_id = str(record.get("tool_call_id") or "")
            active = dict(state["active_tools"])
            call = active.pop(call_id, {})
            state["active_tools"] = active
            decision = _tt_effect_decision(record)
            side_effects.append(decision)
            completed = list(state["completed_tools"])
            completed.append({
                "tool_call_id": call_id,
                "tool_name": str(record.get("tool_name") or call.get("tool_name") or ""),
                "is_error": bool(record.get("is_error")),
                "content_digest": str(record.get("content_digest") or ""),
                "sequence": record.get("_sequence"),
                "replay_decision": decision.get("action"),
                "side_effect_status": decision.get("side_effect_status"),
            })
            state["completed_tools"] = completed
            status = "error" if record.get("is_error") else "ok"
        elif typ == "approval_requested":
            request_id = str(record.get("request_id") or "")
            pending = dict(state["pending_approvals"])
            pending[request_id] = {
                "tool_call_id": record.get("tool_call_id", ""),
                "tool_name": record.get("tool_name", ""),
                "reason": str(record.get("reason") or "")[:300],
                "sequence": record.get("_sequence"),
            }
            state["pending_approvals"] = pending
            status = "waiting"
        elif typ == "approval_resolved":
            request_id = str(record.get("request_id") or "")
            pending = dict(state["pending_approvals"])
            resolved = pending.pop(request_id, {})
            state["pending_approvals"] = pending
            decisions = list(state["decisions"])
            decisions.append({
                "request_id": request_id,
                "decision": str(record.get("decision") or record.get("answered") or ""),
                "tool_name": resolved.get("tool_name", ""),
                "sequence": record.get("_sequence"),
            })
            state["decisions"] = decisions
            status = str(record.get("decision") or record.get("answered") or "resolved")
        elif typ in {"security_decision", "guardrail"}:
            decisions = list(state["decisions"])
            decisions.append({
                "sequence": record.get("_sequence"),
                "type": typ,
                "guardrail_type": record.get("guardrail_type", ""),
                "tool_call_id": record.get("tool_call_id", ""),
                "blocked": bool(record.get("blocked")),
                "action": str(record.get("action") or ""),
            })
            state["decisions"] = decisions
            status = "denied" if record.get("blocked") else "ok"
        elif typ == "memory":
            ops = list(state["memory_ops"])
            ops.append({
                "sequence": record.get("_sequence"),
                "event": record.get("memory_event", ""),
                "action": record.get("action", ""),
                "scope": record.get("scope", ""),
                "status": record.get("status", ""),
                "source": record.get("source", ""),
                "memory_id": record.get("memory_id", ""),
                "candidate_id": record.get("candidate_id", ""),
            })
            state["memory_ops"] = ops
        elif typ == "compaction":
            compactions = list(state["compactions"])
            compactions.append({
                "sequence": record.get("_sequence"),
                "before_tokens": record.get("before_tokens"),
                "after_tokens": record.get("after_tokens"),
                "strategy": record.get("strategy", ""),
                "checkpoint_id": record.get("checkpoint_id", ""),
            })
            state["compactions"] = compactions
        elif typ == "plan_updated":
            state["plan"] = {
                "items": list(record.get("items") or []),
                "statuses": list(record.get("statuses") or []),
                "active_index": record.get("active_index", 0),
                "explanation": record.get("explanation", ""),
            }
        elif typ in {"run_finished", "run_failed", "run_cancelled"}:
            state["run_status"] = (
                "failed" if typ == "run_failed"
                else "cancelled" if typ == "run_cancelled" else "succeeded")
            status = str(state["run_status"])
        if typ in _TIMELINE_TYPES:
            digest = _tt_state_digest(state, history_digest)
            entry = {
                "index": len(timeline) + 1,
                "sequence": int(record.get("_sequence") or index + 1),
                "record_index": index,
                "timestamp": float(record.get("_timestamp") or record.get("ts") or 0.0),
                "type": typ,
                "kind": _tt_timeline_kind(typ),
                "label": _tt_label(record),
                "status": status,
                "turn_id": str(record.get("turn_id") or state.get("turn_id") or ""),
                "step": int(record.get("step") or state.get("step", 0)),
                "event_digest": str(record.get("_digest") or ""),
                "history_size": len(history),
                "history_digest": history_digest,
                "state_digest": digest,
                "summary": {
                    "tool_name": str(record.get("tool_name") or ""),
                    "tool_call_id": str(record.get("tool_call_id") or ""),
                    "model": str(record.get("model") or ""),
                    "is_error": bool(record.get("is_error")),
                    "reason": str(record.get("reason") or "")[:300],
                },
            }
            timeline.append(entry)
    return {
        "timeline": timeline, "state": state, "history": history,
        "mismatches": mismatches, "verified": verified, "checked": checked,
        "side_effects": side_effects,
    }


def _tt_attach_checkpoints(
    workspace_root: Path,
    session_id: str,
    timestamp: float,
) -> dict[str, object]:
    output: dict[str, Any] = {
        "file_groups": [], "context_checkpoints": [], "state_bundles": [],
    }
    if not session_id:
        return output
    try:
        from .checkpoint import CheckpointManager
        groups = []
        for group in CheckpointManager(workspace_root)._groups:
            if group.session_id and group.session_id != session_id:
                continue
            if group.ts and timestamp and group.ts > timestamp:
                continue
            groups.append({
                "seq": group.seq, "label": group.label, "ts": group.ts,
                "turn_id": group.turn_id, "session_id": group.session_id,
                "files": [
                    {"rel": item.rel, "existed": item.existed}
                    for item in group.files
                ],
            })
        output["file_groups"] = groups[-20:]
    except Exception as exc:
        output["file_groups_error"] = f"{type(exc).__name__}: {exc}"
    try:
        from krelcode.decision.agent.context.context_checkpoint_store import ContextCheckpointStore
        records = ContextCheckpointStore(workspace_root).list(limit=200)
        filtered = [
            item for item in records
            if (not session_id or item.get("session_id") == session_id)
            and (not timestamp or float(str(item.get("created_at") or 0.0)) <= timestamp)
        ]
        output["context_checkpoints"] = list(reversed(filtered[-10:]))
    except Exception as exc:
        output["context_checkpoints_error"] = f"{type(exc).__name__}: {exc}"
    try:
        from krelcode.state.storage.state_store import LocalTransactionalStateStore
        bundles = LocalTransactionalStateStore(workspace_root).list_for_session(session_id)
        filtered_bundles = [
            item for item in bundles
            if not timestamp or item.created_at <= timestamp
        ]
        output["state_bundles"] = [
            {
                "bundle_id": item.bundle_id, "turn_id": item.turn_id,
                "task_id": item.task_id, "created_at": item.created_at,
                "sequence": item.sequence, "snapshot_digest": item.snapshot_digest,
                "context_checkpoint_id": item.context_checkpoint_id,
                "history_digest": item.history_digest,
                "status": str(getattr(item.status, "value", item.status)),
            }
            for item in filtered_bundles[-10:]
        ]
    except Exception as exc:
        output["state_bundles_error"] = f"{type(exc).__name__}: {exc}"
    try:
        from .checkpoint import workspace_timeline_info
        output["workspace"] = workspace_timeline_info(workspace_root, session_id, timestamp)
    except Exception as exc:
        output["workspace_error"] = f"{type(exc).__name__}: {exc}"
    return output


def _tt_select_target(
    records: Sequence[Mapping[str, Any]],
    timeline: Sequence[Mapping[str, Any]],
    target: Optional[int],
) -> Optional[Mapping[str, Any]]:
    if not timeline:
        return None
    if target is None:
        return timeline[-1]
    for entry in timeline:
        if int(entry.get("index", 0)) == int(target):
            return entry
    for entry in timeline:
        if int(entry.get("sequence", 0)) == int(target):
            return entry
    candidate = [entry for entry in timeline if int(entry.get("sequence", 0)) <= int(target)]
    return candidate[-1] if candidate else timeline[-1]


def build_time_travel_report(
    workspace_root: Path,
    *,
    session_id: str = "",
    run_id: str = "",
    sequence: Optional[int] = None,
) -> dict[str, object]:
    from .session_files import load_time_travel_records, _tt_digest
    records, meta = load_time_travel_records(
        workspace_root, session_id=session_id, run_id=run_id)
    resolved_session = str(meta.get("session_id") or session_id)
    if not records:
        return {
            "schema": "time-travel-v1", "session_id": resolved_session,
            "run_id": run_id, "source": "", "timeline": [],
            "selected": None, "state": None,
            "replay": {
                "deterministic": False, "verified": False, "checked": 0,
                "verified_steps": 0, "mismatches": [],
                "reason": "no_recorded_timeline",
            },
            "metadata": {**meta, "read_only": False, "content_free": False},
        }
    full = _fold_time_travel(records)
    timeline: list[dict[str, Any]] = full["timeline"]
    selected_entry = _tt_select_target(records, timeline, sequence)
    selected_state: dict[str, Any] | None = None
    selected_payload: dict[str, Any] | None = None
    replay_payload: dict[str, Any] = {
        "deterministic": bool(
            full["mismatches"] == [] and full["checked"] > 0
            and bool(meta.get("chain_ok", True))),
        "verified": bool(full["mismatches"] == []),
        "checked": full["checked"],
        "verified_steps": full["verified"],
        "mismatches": full["mismatches"],
        "chain_ok": bool(meta.get("chain_ok", True)),
    }
    if selected_entry is not None:
        stop = int(selected_entry.get("record_index", 0)) + 1
        selected_fold = _fold_time_travel(records[:stop])
        st = selected_fold["state"]
        history = selected_fold["history"]
        selected_state = {
            **st,
            "history_size": len(history),
            "history_digest": _tt_digest(history),
            "history_tail": _tt_history_tail(history),
            "state_digest": selected_entry.get("state_digest"),
            "files_touched": list(st.get("files_touched", [])),
        }
        checkpoints = _tt_attach_checkpoints(
            workspace_root, resolved_session,
            float(selected_entry.get("timestamp") or 0.0))
        selected_state["checkpoints"] = checkpoints
        selected_payload = {
            "index": selected_entry.get("index"),
            "sequence": selected_entry.get("sequence"),
            "timestamp": selected_entry.get("timestamp"),
            "type": selected_entry.get("type"),
            "label": selected_entry.get("label"),
            "state": selected_state,
            "workspace": (selected_state or {}).get("checkpoints", {}).get("workspace", {})
            if isinstance((selected_state or {}).get("checkpoints"), Mapping) else {},
        }
    return {
        "schema": "time-travel-v1",
        "session_id": resolved_session,
        "run_id": run_id,
        "source": meta.get("source", ""),
        "timeline": timeline,
        "selected": selected_payload,
        "state": selected_state,
        "replay": replay_payload,
        "fork": {
            "supported": bool(timeline),
            "targets": [
                {
                    "index": item.get("index"), "sequence": item.get("sequence"),
                    "label": item.get("label"), "type": item.get("type"),
                    "step": item.get("step"),
                }
                for item in timeline
            ],
        },
        "metadata": {
            **meta,
            "read_only_projection": True,
            "content_free": False,
            "deterministic_replay": "recorded_facts_only",
            "live_rerun_supported": "cli_or_control",
        },
    }


def replay_time_travel(
    workspace_root: Path,
    *,
    session_id: str = "",
    run_id: str = "",
    sequence: Optional[int] = None,
) -> dict[str, object]:
    from .session_files import load_time_travel_records, _tt_digest
    records, meta = load_time_travel_records(
        workspace_root, session_id=session_id, run_id=run_id)
    full = _fold_time_travel(records)
    timeline: list[dict[str, Any]] = full["timeline"]
    selected = _tt_select_target(records, timeline, sequence)
    stop = (int(selected.get("record_index", 0)) + 1
            if selected is not None else len(records))
    folded = _fold_time_travel(records[:stop])
    mismatches = folded["mismatches"]
    steps = [
        {
            "sequence": item.get("sequence"),
            "type": item.get("type"),
            "kind": item.get("kind"),
            "label": item.get("label"),
            "action": "replay_recorded",
            "verified": True,
        }
        for item in timeline
        if int(item.get("record_index", 0)) < stop
    ]
    effects = folded["side_effects"]
    deterministic = (
        not mismatches and bool(meta.get("chain_ok", True))
        and (folded["checked"] > 0 or not records))
    return {
        "schema": "time-travel-replay-v1",
        "session_id": str(meta.get("session_id") or session_id),
        "run_id": run_id,
        "sequence": selected.get("sequence") if selected else None,
        "deterministic": bool(deterministic),
        "verified": bool(deterministic),
        "checked_steps": folded["checked"],
        "verified_steps": folded["verified"],
        "mismatches": mismatches,
        "state_digest": _tt_digest({
            "history_digest": _tt_digest(folded["history"]),
            "state": folded["state"],
        }),
        "history_digest": _tt_digest(folded["history"]),
        "steps": steps,
        "side_effects": effects,
        "replay_policy": {
            "mode": "recorded_facts_only",
            "no_live_model_calls": True,
            "no_tool_side_effects_executed": True,
        },
        "metadata": {**meta, "replayed_records": stop},
    }
