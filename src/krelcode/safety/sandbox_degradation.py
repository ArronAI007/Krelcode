"""Operator-facing helpers for sandbox backend degradation.

``ExecutionSandbox`` already records ``requested_backend`` and the effective
``backend``; this module turns that difference into wording and events without
growing ``sandbox.py`` (which is frozen at its historical size by the
architecture ratchet).

Why a separate module: "auto could not find an OS-level backend" is an operator
concern (banner, doctor, telemetry), not part of preparing sandboxed argv.
"""

from __future__ import annotations

from .sandbox import ExecutionSandbox

__all__ = [
    "degradation_notice",
    "degradation_reason",
    "is_degraded",
]


def is_degraded(sandbox: ExecutionSandbox) -> bool:
    """True when the requested backend was not the effective backend."""
    return sandbox.backend != sandbox.requested_backend


def degradation_reason(sandbox: ExecutionSandbox) -> str:
    if not is_degraded(sandbox):
        return ""
    platform = sandbox.process_platform
    if platform.windows or platform.system.lower().startswith("win"):
        # Explicit non-support: there is no AppContainer/Job Object backend yet.
        # Do not let "auto" imply kernel-level isolation on Windows.
        return (
            "Windows auto 不启用 AppContainer；"
            "当前为 static 命令审计 + taskkill 进程树隔离，"
            "不提供文件/网络隔离。"
            "需要 OS 级隔离请显式 --sandbox-backend appcontainer"
            "（实验，fail-closed）；"
            "或在 [sandbox].require_os_isolation=true 时让启动失败"
        )
    if sandbox.requested_backend == "auto":
        return (
            "auto 未找到可用的 OS 级后端"
            f"（platform={platform.system}），"
            "已回退 static：仅静态命令审计，无文件/网络隔离"
        )
    return (
        f"请求的后端 {sandbox.requested_backend} 不可用，"
        f"已回退 {sandbox.backend}"
    )


def degradation_notice(sandbox: ExecutionSandbox) -> str:
    """One-line operator message; empty when no degradation."""
    if not is_degraded(sandbox):
        return ""
    return (
        f"[sandbox] 已降级: requested={sandbox.requested_backend} "
        f"effective={sandbox.backend} "
        f"platform={sandbox.process_platform.system} "
        f"（{degradation_reason(sandbox)}）"
    )
