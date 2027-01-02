"""会话、历史和导出类内置命令 handlers。"""

from __future__ import annotations

import json
import shlex

from krelcode.core.codec import history_from_dicts
from krelcode.core.layout import WorkspaceLayout
from krelcode.core.messages import Message
from pathlib import Path
from typing import Any, List, Mapping, Optional, cast

from krelcode.decision.agent.context.context_checkpoint_ports import CheckpointLoopPort
from ...export import export_native_session, export_session
from ...lifecycle import (
    SessionConfirmationRequired,
    SessionLifecycleError,
)
from ...manager import (
    SessionInfo,
    format_sessions,
    inspect_session,
    list_sessions,
    resolve_resume_target,
    search_sessions,
)
from ...branch_summary import abandoned_suffix, summarize_branch
from ...entry_tree import (
    build_entry_tree,
    entry_history,
    flatten_entry_tree,
    load_entry_records,
    render_entry_tree,
)
from ...restore import restore_session
from ...rewind import RewindError
from ...session_tree import (
    SessionNode,
    build_session_tree,
    flatten_tree,
    render_tree,
)
from ..builtin import render_help
from ..context import CommandContext
from ..types import CommandResult


def _ok(*output: str, clear_tool_outputs: bool = False) -> CommandResult:
    return CommandResult(
        handled=True,
        output=tuple(output),
        clear_tool_outputs=clear_tool_outputs,
    )


async def handle_help(ctx: CommandContext) -> CommandResult:
    return _ok(render_help(ctx.command_registry))


async def handle_history(ctx: CommandContext) -> CommandResult:
    """``/history [--raw]``：默认模型视图；``--raw`` 展示 entry 原文（含被压缩内容）。"""
    raw = "--raw" in ctx.request.arguments
    messages = _raw_history(ctx) if raw else list(ctx.loop.history)
    if messages is None:
        return _ok("  （当前会话没有 entry 记录，无法展示原文）")
    output: list[str] = [
        f"  （视图：{'raw（entry 原文）' if raw else 'model（发给模型的历史）'}）"]
    for message in messages:
        content = message.content or ""
        extra = (f" tool_calls={[tc.name for tc in message.tool_calls]}"
                 if message.tool_calls else "")
        output.append(f"  [{message.role}]{extra} {content}")
    return _ok(*output)


def _raw_history(ctx: CommandContext) -> Optional[List[Message]]:
    """从会话文件的 entry 事实流读出原文；无 entry 时返回 None。"""
    path = ctx.session_path or (
        ctx.session_lifecycle.session_path
        if ctx.session_lifecycle is not None else None)
    if not path:
        return None
    from ....session.entry_store import load_history_projection

    history, _stats = load_history_projection(Path(path), view="raw")
    return list(history) if history else None


async def handle_session(ctx: CommandContext) -> CommandResult:
    path = (ctx.session_lifecycle.session_path
            if ctx.session_lifecycle is not None
            else (Path(ctx.session_path) if ctx.session_path else None))
    if path is None:
        return _ok("  当前会话: （未启用，--no-session）")
    info = inspect_session(path)
    lines = [f"  当前会话文件: {path}"]
    if info is not None:
        lines.append(f"  标题: {info.title or '(未命名)'}")
        if info.parent_id:
            lines.append(f"  父会话: {info.parent_id}")
        if info.provider or info.model:
            lines.append(f"  模型: {info.provider or '?'} / {info.model or '?'}")
    return _ok(*lines)


async def handle_sessions(ctx: CommandContext) -> CommandResult:
    if ctx.sessions_dir is None:
        return _ok("  （会话目录未知）")
    arguments = ctx.request.arguments.strip()
    if arguments.startswith("search"):
        query = arguments[len("search"):].strip()
        if not query:
            return _ok("  用法: /sessions search <关键词>")
        infos = search_sessions(ctx.sessions_dir, query)
        if not infos:
            return _ok(f"  （没有匹配 {query!r} 的会话）")
        return _ok(format_sessions(infos))
    if arguments:
        return _ok("  用法: /sessions | /sessions search <关键词>")
    return _ok(format_sessions(list_sessions(ctx.sessions_dir)))


def _tree_rows(roots: list[SessionNode]) -> tuple[dict[str, object], ...]:
    rows: list[dict[str, object]] = []

    def visit(node: SessionNode, depth: int, parent: str) -> None:
        session_id = node.session_id
        rows.append({
            "id": session_id,
            "label": node.info.title or node.info.preview or "(未命名)",
            "depth": depth,
            "parent": parent,
        })
        for child in node.children:
            visit(child, depth + 1, session_id)

    for root in roots:
        visit(root, 0, "")
    return tuple(rows)


async def handle_tree(ctx: CommandContext) -> CommandResult:
    if ctx.sessions_dir is None:
        return _ok("  （会话目录未知）")
    infos = list_sessions(ctx.sessions_dir)
    roots = build_session_tree(infos)
    current_id = ""
    if ctx.session_lifecycle is not None and ctx.session_lifecycle.session_path:
        current_id = ctx.session_lifecycle.session_path.stem
    arguments = ctx.request.arguments.strip()
    if arguments == "entries" or arguments.startswith("entries "):
        return await _handle_entry_tree(ctx, arguments[len("entries"):].strip())
    if not arguments:
        return CommandResult(
            handled=True,
            output=tuple(render_tree(roots, current_id=current_id)),
            data={
                "tree_rows": _tree_rows(roots),
                "current": current_id,
            },
        )
    try:
        selected = int(arguments)
    except ValueError:
        return _ok("  用法: /tree | /tree <n>")
    flat = flatten_tree(roots)
    if not 1 <= selected <= len(flat):
        return _ok(f"  分支编号超出范围（1-{len(flat)}）")
    target = flat[selected - 1]
    target_id = target.session_id or target.path.stem
    if target_id == current_id:
        return _ok("  已经在该分支上")
    if ctx.session_lifecycle is None:
        return _ok("  （会话分支切换不可用）")
    summary = summarize_branch(
        tuple(ctx.loop.history)[-40:],
        from_turn="current",
        to_turn=target_id,
    )
    output: list[str] = []
    restored = ctx.session_lifecycle.resume(target.path, log=output.append)
    if restored and summary:
        ctx.loop.add_runtime_context([summary], source="branch_summary")
        recorder = ctx.loop.services.session.recorder
        if recorder is not None:
            recorder.record_branch_summary(
                summary, from_turn="current", to_turn=target_id)
    return _ok(
        *output,
        f"  [tree] 已切换到分支: {target.title or target_id}",
        clear_tool_outputs=restored,
    )


async def _handle_entry_tree(ctx: CommandContext, arguments: str) -> CommandResult:
    path = (
        ctx.session_lifecycle.session_path
        if ctx.session_lifecycle is not None
        else None
    ) or ctx.session_path
    if path is None:
        return _ok("  （当前没有会话文件）")
    records: list[dict[str, object]] = []
    if ctx.sessions_dir is not None:
        infos = {info.session_id: info for info in list_sessions(ctx.sessions_dir)}
        current_info = infos.get(Path(path).stem)
        seen: set[str] = set()
        chain: list[SessionInfo] = []
        while current_info is not None and current_info.session_id not in seen:
            seen.add(current_info.session_id)
            chain.append(current_info)
            current_info = infos.get(current_info.parent_id)
        for item in reversed(chain):
            records.extend(load_entry_records(item.path))
    if not records:
        records = load_entry_records(Path(path))
    roots = build_entry_tree(records)
    recorder = ctx.loop.services.session.recorder
    current_id = recorder.current_entry_id if recorder is not None else ""
    if not arguments:
        return _ok(*render_entry_tree(roots, current_id=current_id))
    try:
        selected = int(arguments)
    except ValueError:
        return _ok("  用法: /tree entries [n]")
    flat = flatten_entry_tree(roots)
    if not 1 <= selected <= len(flat):
        return _ok(f"  entry 编号超出范围（1-{len(flat)}）")
    node = flat[selected - 1]
    target_history = entry_history(node, roots)
    if not target_history:
        return _ok("  该 entry 没有可恢复的历史")
    current_history = list(ctx.loop.history)
    if target_history and target_history[0].role != "system" and current_history:
        target_history.insert(0, current_history[0])
    if ctx.session_lifecycle is None:
        return _ok("  （会话分支切换不可用）")
    summary = summarize_branch(
        abandoned_suffix(current_history, target_history),
        from_turn=str(selected),
        to_turn="tree-entry",
    )
    try:
        fork_path = ctx.session_lifecycle.fork(
            f"Tree · entry {selected}", history=target_history)
    except SessionLifecycleError as exc:
        return _ok(f"  [tree] {exc}")
    if summary:
        ctx.loop.add_runtime_context([summary], source="branch_summary")
        new_recorder = ctx.loop.services.session.recorder
        if new_recorder is not None:
            new_recorder.record_branch_summary(
                summary, from_turn=str(selected), to_turn="tree-entry")
    return _ok(
        f"  [tree] 已从 entry {selected} 创建分支: {fork_path}",
        clear_tool_outputs=True,
    )


async def handle_resume(ctx: CommandContext) -> CommandResult:
    target = ctx.request.arguments or "latest"
    path = resolve_resume_target(target, ctx.sessions_dir)
    if path is None:
        return _ok(f"  （找不到会话: {target}；用 /sessions 查看列表）")
    output: list[str] = []
    if ctx.session_lifecycle is not None:
        restored = ctx.session_lifecycle.resume(path, log=output.append)
    else:
        restored = restore_session(
            cast(CheckpointLoopPort, ctx.loop), path, log=output.append)
    return _ok(*output, clear_tool_outputs=restored)


async def handle_fork(ctx: CommandContext) -> CommandResult:
    if ctx.session_lifecycle is None:
        return _ok("  （会话分支不可用）")
    arguments = ctx.request.arguments.strip()
    fork_parts = arguments.split(maxsplit=2)
    if fork_parts and fork_parts[0] == "--turn":
        if ctx.rewind is None:
            return _ok("  （历史 turn 分叉不可用）")
        parts = fork_parts
        if len(parts) < 2:
            return _ok("  用法: /fork --turn <n> [名称]")
        try:
            turn_index = int(parts[1])
            title = parts[2] if len(parts) > 2 else ""
        except ValueError:
            return _ok("  turn 编号必须是正整数")
        try:
            fork_result = ctx.rewind.fork_turn(turn_index, title)
        except RewindError as exc:
            return _ok(f"  [fork] {exc}")
        return _ok(
            f"  [fork] 已从 turn {fork_result.source_turn}"
            f" 创建并切换到: {fork_result.path}",
            "  仅分叉 history + plan；工作区文件保持当前状态",
            clear_tool_outputs=True,
        )
    try:
        path = ctx.session_lifecycle.fork(arguments)
    except SessionLifecycleError as exc:
        return _ok(f"  [fork] {exc}")
    return _ok(f"  [fork] 已创建并切换到: {path}", clear_tool_outputs=True)


async def handle_rewind(ctx: CommandContext) -> CommandResult:
    if ctx.rewind is None:
        return _ok("  （对话级 rewind 未启用）")
    arguments = ctx.request.arguments.strip()
    if not arguments or arguments == "list":
        return _ok(*ctx.rewind.timeline.render_lines())
    parts = arguments.split(maxsplit=2)
    if parts and parts[0] == "fork":
        if len(parts) < 2:
            return _ok("  用法: /rewind fork <n> [名称]")
        try:
            turn_index = int(parts[1])
            title = parts[2] if len(parts) > 2 else ""
        except ValueError:
            return _ok("  turn 编号必须是正整数")
        try:
            rewind_fork_result = ctx.rewind.fork_turn(turn_index, title)
        except RewindError as exc:
            return _ok(f"  [rewind fork] {exc}")
        return _ok(
            f"  [rewind fork] 已从 turn {rewind_fork_result.source_turn}"
            f" 创建并切换到: {rewind_fork_result.path}",
            "  仅分叉 history + plan；工作区文件保持当前状态",
            clear_tool_outputs=True,
        )
    try:
        turn_index = int(arguments)
        rewind_result = ctx.rewind.rewind(turn_index)
    except ValueError:
        return _ok(
            "  用法: /rewind [n|list] | /rewind fork <n> [名称]")
    except RewindError as exc:
        return _ok(f"  [rewind] {exc}")
    files = rewind_result.files
    detail = (
        f"恢复 {len(files.restored)} 个文件、删除 {len(files.deleted)} 个新建文件"
        if files.groups else "该范围没有可恢复的文件 checkpoint")
    return _ok(
        f"  [rewind] 已回到 turn {rewind_result.target_index} 开始前"
        f"（{rewind_result.label}）；移除 {rewind_result.removed_turns} 轮",
        f"  history + plan 已恢复；{detail}",
        "  注意：run_command 造成的文件修改不在 checkpoint 追踪范围",
        clear_tool_outputs=True,
    )


async def handle_rename(ctx: CommandContext) -> CommandResult:
    title = ctx.request.arguments.strip()
    if not title:
        return _ok("  用法: /rename <名称>")
    if ctx.session_lifecycle is None:
        return _ok("  （会话重命名不可用）")
    try:
        path = ctx.session_lifecycle.rename(title)
    except SessionLifecycleError as exc:
        return _ok(f"  [rename] {exc}")
    return _ok(f"  [rename] 已重命名: {title}", f"  会话文件: {path}")


async def handle_delete(ctx: CommandContext) -> CommandResult:
    if ctx.session_lifecycle is None:
        return _ok("  （会话删除不可用）")
    parts = ctx.request.arguments.split()
    force = "--force" in parts
    targets = [part for part in parts if part != "--force"]
    if len(targets) != 1:
        return _ok("  用法: /delete <n|path> [--force]")
    try:
        deleted = ctx.session_lifecycle.delete(targets[0], confirmed=force)
    except SessionConfirmationRequired:
        return _ok(
            f"  [delete] 将归档会话: {targets[0]}",
            f"  确认后执行: /delete {targets[0]} --force",
        )
    except SessionLifecycleError as exc:
        return _ok(f"  [delete] {exc}")
    return _ok(
        f"  [delete] 已归档: {deleted.source.name}",
        f"  可恢复位置: {deleted.archive_path}",
    )


async def handle_export(ctx: CommandContext) -> CommandResult:
    redactor = ctx.loop.services.core.redactor
    # 导出是"取回我的数据"：优先用 entry 原文（raw），不被压缩摘要替代。
    history = _raw_history(ctx) or list(ctx.loop.history)
    try:
        if ctx.request.arguments:
            path = Path(ctx.request.arguments)
            if path.suffix.lower() == ".json":
                out = export_native_session(
                    history, path,
                    metadata=(ctx.session_lifecycle.metadata
                              if ctx.session_lifecycle is not None else None),
                    redactor=redactor)
            else:
                out = export_session(history, path, redactor=redactor)
        else:
            out = export_session(
                ctx.loop.history,
                export_dir=_layout(ctx.workspace_root).exports,
                redactor=redactor)
    except OSError as exc:
        return _ok(f"  [export] 导出失败: {exc}")
    return _ok(f"  [export] 已导出: {out}")


async def handle_reset(ctx: CommandContext) -> CommandResult:
    ctx.loop.reset()
    if ctx.rewind is not None:
        ctx.rewind.timeline.clear()
    return _ok("（历史已清空）", clear_tool_outputs=True)


def _layout(root: Path) -> WorkspaceLayout:
    return WorkspaceLayout.for_workspace(root)


async def handle_timeline(ctx: CommandContext) -> CommandResult:
    """``/timeline``：逐 step 状态检查、确定性重放与检查点分叉重跑。"""
    path = ctx.session_lifecycle.session_path if ctx.session_lifecycle is not None else Path(ctx.session_path) if ctx.session_path else None
    if path is None:
        return _ok("  （当前没有会话时间线）")
    from ...restore import build_time_travel_report, replay_time_travel
    from ...rewind import create_time_travel_fork_plan
    session_id = path.stem
    arguments = ctx.request.arguments.strip()
    try:
        parts = shlex.split(arguments) if arguments else []
    except ValueError as exc:
        return _ok(f"  [timeline] 参数解析失败: {exc}")
    command = parts[0] if parts else "list"
    target: Optional[int] = None
    if command in {"list", "inspect", "replay", "fork"} and len(parts) >= 2:
        try:
            target = int(parts[1])
        except ValueError:
            target = None
    if command == "blob":
        import re
        from krelcode.core.fsutils import ContentBlobStore
        layout = _layout(ctx.workspace_root)
        blobs = ContentBlobStore(layout.time_travel / "blobs")
        sub = parts[1] if len(parts) > 1 else "stats"
        if sub == "get" and len(parts) >= 3:
            try:
                text = blobs.get_text(parts[2])
            except (ValueError, FileNotFoundError) as exc:
                return _ok(f"  [timeline blob] {exc}")
            return _ok(f"  ref={parts[2]} · chars={len(text)}", text[:2000])
        if sub == "gc":
            refs: set[str] = set()
            for path in layout.time_travel.glob("*.jsonl"):
                try:
                    text = path.read_text(encoding="utf-8")
                except OSError:
                    continue
                refs.update(re.findall(r"blob:sha256:[0-9a-f]{64}", text))
            gc_result = blobs.prune(refs, dry_run="--dry-run" in parts)
            removed_items = gc_result.get("removed")
            return _ok(
                f"  [timeline blob] removed={len(removed_items) if isinstance(removed_items, list) else 0} "
                f"kept={gc_result.get('kept')} freed_bytes={gc_result.get('freed_bytes')} "
                f"dry_run={gc_result.get('dry_run')}")
        stats = blobs.stats()
        return _ok(
            f"  blob store: count={stats.get('count')} bytes={stats.get('total_bytes')}",
            "  用法: /timeline blob get <ref> | /timeline blob gc [--dry-run]")
    if command == "workspace":
        from ...lifecycle import WorkspaceSnapshotStore
        store = WorkspaceSnapshotStore(ctx.workspace_root)
        sub = parts[1] if len(parts) > 1 else "list"
        if sub == "list":
            snapshots = store.list_snapshots(session_id=session_id, limit=50)
            if not snapshots:
                return _ok("  （没有 workspace checkpoint）")
            lines = ["  workspace checkpoints:"]
            for snapshot_item in snapshots:
                lines.append(
                    f"  {snapshot_item.get('snapshot_id')} · {float(snapshot_item.get('created_at') or 0):.0f} · "
                    f"step={snapshot_item.get('step')} · {snapshot_item.get('event')}/{snapshot_item.get('phase')} · "
                    f"{snapshot_item.get('stats', {}).get('file_count')} files · {snapshot_item.get('coverage')}")
            return _ok(*lines)
        if sub == "preview" and len(parts) >= 3:
            try:
                preview = store.preview_restore(parts[2], include_diff=True)
            except ValueError as exc:
                return _ok(f"  [timeline workspace] {exc}")
            lines = [
                f"  snapshot {preview.get('snapshot_id')} · restore={len(preview.get('restore_files') or [])} conflicts={len(preview.get('conflicts') or [])} extras={len(preview.get('extras') or [])}",
                f"  requires_confirmation={preview.get('requires_confirmation')} · coverage={preview.get('coverage')}",
            ]
            for rel, diff in (preview.get("diffs") or {}).items():
                lines.append(f"  --- {rel} ({diff.get('status') or diff.get('binary')})")
                if diff.get("preview"):
                    lines.extend("    " + line for line in str(diff["preview"]).splitlines()[:20])
            return _ok(*lines)
        if sub == "restore" and len(parts) >= 3:
            mode = "abort"
            force = "--force" in parts
            delete_extra = "--delete-extra" in parts
            if "--mode" in parts:
                idx = parts.index("--mode")
                if idx + 1 < len(parts):
                    mode = parts[idx + 1]
            try:
                restore_result = store.restore(
                    parts[2], mode=mode, force=force,
                    delete_extra=delete_extra, session_id=session_id)
            except ValueError as exc:
                return _ok(f"  [timeline workspace] {exc}")
            def _count(key: str) -> int:
                value = restore_result.get(key)
                return len(value) if isinstance(value, list) else 0
            lines = [
                f"  status={restore_result.get('status')} · restored={_count('restored')} "
                f"merged={_count('merged')} deleted={_count('deleted')} "
                f"skipped={_count('skipped_conflicts')}",
                f"  safety_snapshot={restore_result.get('safety_snapshot_id') or '-'}",
            ]
            if restore_result.get("status") in {"conflict_requires_force", "aborted"}:
                lines.append("  存在冲突或未确认恢复；请先 preview，显式 --mode apply --force 覆盖或 --mode keep_current")
            return _ok(*lines)
        return _ok("  用法: /timeline workspace [list|preview <snapshot>|restore <snapshot> --mode abort|keep_current|apply|merge [--force] [--delete-extra]]")
    if command == "git":
        from krelcode.state.storage.state_store import ShadowGitStore
        from ...lifecycle import WorkspaceSnapshotStore
        shadow = ShadowGitStore(ctx.workspace_root)
        sub = parts[1] if len(parts) > 1 else "log"
        if sub == "sync":
            try:
                if len(parts) >= 3:
                    snapshot = WorkspaceSnapshotStore(ctx.workspace_root).load(parts[2])
                else:
                    snapshot = None
                result = shadow.sync_latest_snapshot(snapshot)
            except Exception as exc:
                return _ok(f"  [timeline git] {exc}")
            return _ok(
                f"  [timeline git] synced {result.get('snapshot_id')} -> {result.get('commit')}",
                f"  ref={result.get('ref')} (isolated shadow repo; user git untouched)")
        limit = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 20
        git_index = shadow.memory_index(session_id=session_id, limit=limit)
        if not git_index.get("commits"):
            return _ok("  （shadow git 尚无记录；先运行 /timeline git sync）")
        lines = [f"  shadow git memory index · session={session_id} · {git_index.get('count')} commits"]
        raw_commits = git_index.get("commits")
        for entry in raw_commits if isinstance(raw_commits, list) else []:
            if isinstance(entry, Mapping):
                lines.append(
                    f"  {str(entry.get('commit') or '')[:12]} · {entry.get('event')}/{entry.get('phase')} "
                    f"step={entry.get('step')} · {len(entry.get('changed_files') or [])} files · {entry.get('checkpoint_id')}")
        return _ok(*lines)
    if command == "list":
        report = build_time_travel_report(ctx.workspace_root, session_id=session_id)
        raw_timeline = report.get("timeline")
        timeline: list[Mapping[str, Any]] = [
            item for item in raw_timeline if isinstance(item, Mapping)
        ] if isinstance(raw_timeline, list) else []
        if not timeline:
            return _ok("  （没有可用的时间旅行记录；会话尚未产生事件或 recorder 未启用）")
        lines = [f"  session {session_id} · source={report.get('source')} · records={len(timeline)}"]
        for timeline_entry in timeline:
            lines.append(
                f"  [{timeline_entry.get('index')}] seq={timeline_entry.get('sequence')} step={timeline_entry.get('step')} "
                f"{str(timeline_entry.get('kind') or ''):<9} {str(timeline_entry.get('status') or ''):<9} {timeline_entry.get('label')}")
        lines.append("  用法: /timeline inspect <n> | replay [n] | fork <n> --edit <文本> [--force]")
        return _ok(*lines)
    if command == "inspect":
        report = build_time_travel_report(
            ctx.workspace_root, session_id=session_id, sequence=target)
        state = report.get("state")
        selected = report.get("selected")
        if not isinstance(state, Mapping) or not isinstance(selected, Mapping):
            return _ok("  （没有可检查的时间旅行检查点）")
        raw_checkpoints = state.get("checkpoints")
        checkpoints: Mapping[str, Any] = raw_checkpoints if isinstance(raw_checkpoints, Mapping) else {}
        lines = [
            f"  checkpoint [{selected.get('index')}] seq={selected.get('sequence')} · {selected.get('label')}",
            f"  run={state.get('run_status')} · turn={state.get('turn_id') or '-'} · step={state.get('step')} · history={state.get('history_size')} msgs",
            f"  history_digest={str(state.get('history_digest') or '')[:24]} · state_digest={str(state.get('state_digest') or '')[:24]}",
            f"  active_tools={len(state.get('active_tools') or {})} · pending_approvals={len(state.get('pending_approvals') or {})} · memory_ops={len(state.get('memory_ops') or [])}",
            f"  files_touched={', '.join(state.get('files_touched') or []) or '-'}",
            f"  checkpoints: file_groups={len(checkpoints.get('file_groups') or [])} context={len(checkpoints.get('context_checkpoints') or [])} state_bundles={len(checkpoints.get('state_bundles') or [])}",
        ]
        raw_tail = state.get("history_tail")
        for tail in raw_tail if isinstance(raw_tail, list) else []:
            if isinstance(tail, Mapping):
                lines.append(f"  [{tail.get('role')}] {tail.get('preview')}")
        return _ok(*lines)
    if command == "replay":
        result = replay_time_travel(
            ctx.workspace_root, session_id=session_id, sequence=target)
        lines = [
            f"  replay deterministic={result.get('deterministic')} · verified_steps={result.get('verified_steps')}/{result.get('checked_steps')} · mode=recorded_facts_only",
            f"  history_digest={str(result.get('history_digest') or '')[:24]} · state_digest={str(result.get('state_digest') or '')[:24]}",
        ]
        raw_mismatches = result.get("mismatches")
        for mismatch in raw_mismatches if isinstance(raw_mismatches, list) else []:
            if isinstance(mismatch, Mapping):
                lines.append(f"  ! mismatch seq={mismatch.get('sequence')} type={mismatch.get('type')}")
        raw_effects = result.get("side_effects")
        for effect in raw_effects if isinstance(raw_effects, list) else []:
            if isinstance(effect, Mapping):
                lines.append(
                    f"  side-effect {effect.get('tool_name') or '-'}: {effect.get('action')} · {effect.get('reason')}")
        return _ok(*lines)
    if command == "fork":
        if target is None:
            return _ok("  用法: /timeline fork <n> --edit <新输入> [--instruction <提示>] [--force]")
        edit = ""
        instruction = ""
        force = "--force" in parts
        isolated = "--isolated" in parts
        title = ""
        index = 2
        while index < len(parts):
            token = parts[index]
            if token == "--edit" and index + 1 < len(parts):
                edit = parts[index + 1]
                index += 2
            elif token == "--instruction" and index + 1 < len(parts):
                instruction = parts[index + 1]
                index += 2
            elif token == "--force":
                index += 1
            else:
                title = parts[index]
                index += 1
        if not edit and not instruction:
            return _ok("  fork 需要 --edit <新输入> 或 --instruction <提示>")
        try:
            plan = create_time_travel_fork_plan(
                ctx.workspace_root, session_id=session_id, sequence=target,
                edit=edit, instruction=instruction)
        except ValueError as exc:
            return _ok(f"  [timeline fork] {exc}")
        raw_safety = plan.get("safety")
        safety: Mapping[str, Any] = raw_safety if isinstance(raw_safety, Mapping) else {}
        raw_target = plan.get("target")
        target_info: Mapping[str, Any] = raw_target if isinstance(raw_target, Mapping) else {}
        raw_mutation = plan.get("mutation")
        mutation_info: Mapping[str, Any] = raw_mutation if isinstance(raw_mutation, Mapping) else {}
        lines = [
            f"  [timeline fork] plan={plan.get('fork_id')} target={target_info.get('label')}",
            f"  mutation={mutation_info.get('type')} · safe_to_autorun={safety.get('safe_to_autorun')}",
        ]
        raw_plan = plan.get("replay_plan")
        for step in raw_plan if isinstance(raw_plan, list) else []:
            if isinstance(step, Mapping) and step.get("kind") in {"tool", "model"}:
                lines.append(
                    f"  replay {step.get('kind')} seq={step.get('sequence')}: {step.get('action')} "
                    f"{(step.get('tool_name') or step.get('model') or '')}")
        if not safety.get("safe_to_autorun") and not force:
            lines.append("  检测到副作用/需对账操作：默认不自动执行；确认后追加 --force")
            return CommandResult(
                handled=True, output=tuple(lines),
                data={"time_travel_fork": plan.get("fork_id")})
        raw_isolated = plan.get("isolated_workspace")
        isolated_info: Mapping[str, Any] = raw_isolated if isinstance(raw_isolated, Mapping) else {}
        if isolated:
            target_dir = str(isolated_info.get("target") or "")
            prompt = str(plan.get("instruction") or instruction or edit or "")
            if target_dir:
                lines.append(f"  隔离工作区已物化: {target_dir}")
                lines.append(f"  下一步: krelcode --workspace {target_dir} -m {json.dumps(prompt, ensure_ascii=False)}")
            else:
                lines.append("  未找到可用于隔离物化的 workspace checkpoint")
            return CommandResult(
                handled=True, output=tuple(lines),
                data={"time_travel_fork": plan.get("fork_id"),
                      "isolated_workspace": target_dir})
        if ctx.session_lifecycle is None:
            return _ok(*lines, "  （会话分叉不可用）")
        raw_history = plan.get("base_history")
        history = history_from_dicts(
            list(raw_history) if isinstance(raw_history, list) else [])
        fork_title = title.strip() or f"Time Travel fork · {plan.get('fork_id')}"
        try:
            path = ctx.session_lifecycle.fork(fork_title, history=history)
        except Exception as exc:
            return _ok(*lines, f"  [timeline fork] 分叉失败: {exc}")
        prompt = str(plan.get("instruction") or instruction or edit or "")
        lines.append(f"  已从检查点创建并切换到: {path}")
        return CommandResult(
            handled=True,
            output=tuple(lines),
            run_prompt=prompt or None,
            clear_tool_outputs=True,
            data={"time_travel_fork": plan.get("fork_id")},
        )
    return _ok("  用法: /timeline [list|inspect <n>|replay [n]|fork <n> --edit <文本> [--force]]")
