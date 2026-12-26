"""把 CLI 进程的**实时状态**投影给 Web UI。

为什么需要：Web UI 默认只读磁盘 journal（manifest + events.jsonl）。CLI 挂着
提示符等你输入时没有任何事件，面板就只能显示"启动中/无事件 + 全 0"，与终端里
看到的实际状态（会话、模型、token、轮次）不一致。

约束：这里**不用 getattr 探测**（架构门禁禁止对 loop 动态访问）；调用方保证传入
的是 AgentLoop，字段都是显式属性。投影本身只读、零 IO，由 HTTP 线程按需调用。
"""

from __future__ import annotations

import time
from typing import Any, Mapping, Optional

__all__ = ["build_live_status"]


def build_live_status(loop: Any, observability: Any = None) -> Optional[Any]:
    """返回 ``Callable[[], Mapping[str, object]]``；loop 不可用时返回 None。"""
    if loop is None:
        return None

    def snapshot() -> Mapping[str, object]:
        services = loop.services
        core = services.core
        llm = core.llm
        tool_context = core.tool_context
        runtime = tool_context.runtime
        manifest = getattr(observability, "manifest", None)
        mode = runtime.permission_mode
        permission_mode = mode.value if hasattr(mode, "value") else str(mode)
        orchestration = _orchestration_status(core)
        return {
            "run_id": str(manifest.run_id if manifest is not None else ""),
            "status": "running" if loop._turn_prepared else "idle",
            "turn_id": str(loop._current_turn_id or ""),
            "session_id": str(runtime.session_id or ""),
            "task_id": str(loop.current_task_id or ""),
            "provider": str(llm.name or ""),
            "model": str(getattr(llm, "model", "") or ""),
            "permission_mode": permission_mode,
            "total_tokens": int(loop._token_total or 0),
            "messages": len(loop.history),
            "events": int(getattr(observability, "_sequence", 0) or 0),
            "dropped_events": int(
                getattr(observability, "dropped_events", 0) or 0),
            "updated_at": time.time(),
            "orchestration": orchestration,
        }

    return snapshot


def _orchestration_status(core: Any) -> Mapping[str, object] | None:
    subagents = getattr(core, "subagents", None)
    limiter = getattr(subagents, "orchestration_limiter", None)
    snapshot = getattr(limiter, "snapshot", None)
    if not callable(snapshot):
        return None
    try:
        return dict(snapshot().as_dict())
    except Exception as exc:  # 观测失败不能中断 live status，但要让前端看见
        return {"observation_error": f"{type(exc).__name__}: {exc}"}
