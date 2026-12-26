"""会话启动准备：恢复指定会话并挂载 JSONL 录制器。"""

from __future__ import annotations

from krelcode.core.layout import WorkspaceLayout
import argparse
import time
from pathlib import Path
from typing import Callable, Optional, cast

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.core.event_dispatch import SubscriberPolicy
from krelcode.core.redact import SecretRedactor
from krelcode.contracts.runtime_state import RuntimeCheckpointRef
from .continuation import SessionContinuationAdapter
from .memory import MemoryStore, sync_memory_fragment
from .recorder import SessionRecorder, latest_session, new_session_path


def setup_session(
    args: argparse.Namespace,
    loop: AgentLoop,
    log: Callable[[str], None] = print,
    redactor: Optional[SecretRedactor] = None,
    recorder_policy: Optional[SubscriberPolicy] = None,
) -> Optional[Path]:
    """恢复历史（--resume）并挂载 JSONL 录制器；返回会话文件路径或 None。"""
    sessions_dir = _layout(loop.tool_context.workspace_root).sessions
    continuation = SessionContinuationAdapter(loop)
    resumed_from = ""
    resumed_path = None

    if args.resume:
        if args.resume == "latest":
            path = latest_session(sessions_dir)
            if path is None:
                log(f"（{sessions_dir} 下没有可恢复的会话，从空白开始）")
            else:
                if continuation.resume_session(path, log=log) is not None:
                    resumed_from = path.stem
                    resumed_path = path
        else:
            resumed_path = Path(args.resume)
            if continuation.resume_session(resumed_path, log=log) is not None:
                resumed_from = resumed_path.stem

    if args.no_session:
        return None
    session_path = new_session_path(sessions_dir)
    memory_store = loop.services.session.memory
    if memory_store is not None and resumed_from:
        memory_store.copy_session(resumed_from, session_path.stem)
    metadata = {
        "session_id": session_path.stem,
        "title": "",
        "parent_id": resumed_from,
        "provider": str(getattr(loop.services.core.llm, "name", "") or ""),
        "model": str(getattr(loop.services.core.llm, "model", "") or ""),
        "workspace": str(loop.tool_context.workspace_root),
        "created_at": time.time(),
    }
    recorder = SessionRecorder(
        session_path,
        lambda: loop.history,
        redactor=redactor,
        metadata=metadata,
    )
    recorder.attach(loop.services.core.bus, policy=recorder_policy)
    pending_repair = int(
        getattr(loop.services.session, "pending_repair_dropped", 0) or 0)
    if pending_repair:
        # 载入时修复掉的条目：在**新分支**文件里留一条 repair 事实（源会话只读）。
        recorder.record_repair(
            dropped_count=pending_repair, reason="repaired while loading")
        loop.services.session.pending_repair_dropped = 0
    loop.services.session.recorder = recorder
    if memory_store is not None:
        memory_store.bind_session(session_path.stem)
        sync_memory_fragment(loop, cast(MemoryStore, memory_store))
    context_store = loop.services.context.checkpoint
    if context_store is not None and resumed_path is not None:
        source_checkpoint = context_store.latest_for_session(resumed_from)
        if source_checkpoint is not None:
            copied = context_store.copy_reference(
                source_checkpoint,
                session_id=session_path.stem,
                parent_checkpoint_id=source_checkpoint.id,
            )
            if copied is not None:
                recorder.record_context_checkpoint(copied.metadata_record())
                continuation.resume(RuntimeCheckpointRef(
                    checkpoint_id=copied.id,
                    kind="context",
                    session_id=session_path.stem,
                    turn_id=copied.turn_id,
                ))
    return session_path


def _layout(root: Path) -> WorkspaceLayout:
    return WorkspaceLayout.for_workspace(root)
