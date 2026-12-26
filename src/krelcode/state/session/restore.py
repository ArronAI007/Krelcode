"""Session history restoration with full context-checkpoint support."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Callable, cast

from krelcode.decision.agent.prompt.fragments import PromptSnapshot, refresh_registry_snapshot, skills_fragment
from krelcode.decision.agent.context.context_checkpoint_ports import CheckpointLoopPort
from krelcode.decision.agent.prompt.prompt_snapshot_ports import PromptSnapshotHostPort
from krelcode.decision.agent.prompts import build_system_prompt
from krelcode.decision.agent.prompt.cyber_risk import prepend_cyber_risk_prompt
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
