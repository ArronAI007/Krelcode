"""统一的 shell 命令准备入口：静态审计 → 可选自动 user-install → 后端包装。

`run_command` 与 `jobs/shell` 都执行 shell 命令，之前各自复制了一遍
`audit_command` + `prepare_shell`，导致 jobs 路径漏掉 capability_grant 与
user-install 自动回退。收敛到本模块，避免两条路径继续漂移。

审计与包装分成两步（`audit_shell_command` / `wrap_shell_command`），因为
`run_command` 需要在“审计通过之后、包装之前”签发凭据：被审计拒绝的命令
不应该先拿到 Secret Broker 的 grant。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Mapping, Optional

from ..contracts.isolation import TaskCapabilityGrant
from .sandbox import (
    ExecutionSandbox,
    SandboxError,
    SandboxedCommand,
)

__all__ = [
    "AuditedShellCommand",
    "CheckedCommand",
    "SandboxCommandDenied",
    "audit_shell_command",
    "looks_like_user_install",
    "prepare_checked_shell",
    "wrap_shell_command",
]

_USER_INSTALL_HINT_MARKERS = (
    "install", "setup", "bootstrap", "update", "upgrade",
)


@dataclass(frozen=True)
class AuditedShellCommand:
    """静态审计通过后的命令与解析出的权限范围。"""

    command: str
    cwd: Path
    permission_profile: Optional[str]
    capability_grant: Optional[TaskCapabilityGrant] = None
    auto_user_install: bool = False


@dataclass(frozen=True)
class CheckedCommand:
    """审计通过并完成后端包装的命令。"""

    prepared: SandboxedCommand
    auto_user_install: bool = False


class SandboxCommandDenied(RuntimeError):
    """静态审计拒绝（stage="audit"）或后端准备失败（stage="prepare"）。"""

    def __init__(
        self,
        reason: str,
        *,
        stage: str = "audit",
        suggested_permission: Optional[str] = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.stage = stage
        self.suggested_permission = suggested_permission

    def render(self) -> str:
        prefix = (
            "Sandbox 拒绝命令" if self.stage == "audit"
            else "Sandbox 准备失败")
        return f"{prefix}: {self.reason}"


def looks_like_user_install(command: str) -> bool:
    lowered = command.casefold()
    return any(marker in lowered for marker in (
        "install", "installer", "setup", "bootstrap", "postinstall",
        "pip install", "pip3 install", "uv tool install", "uv pip install",
        "npm install", "pnpm add", "yarn add", "git clone",
    ))


def _normalize_profile(permission_profile: Optional[str]) -> Optional[str]:
    if permission_profile is None:
        return None
    text = str(permission_profile).strip().lower()
    if text in {"", "auto"}:
        return None
    return text


async def audit_shell_command(
    sandbox: ExecutionSandbox,
    command: str,
    cwd: Path,
    *,
    permission_profile: Optional[str] = None,
    capability_grant: Optional[TaskCapabilityGrant] = None,
    auto_user_install: bool = True,
    on_auto_user_install: Optional[Callable[[], Awaitable[None]]] = None,
) -> AuditedShellCommand:
    """静态审计；违规抛 `SandboxCommandDenied(stage="audit")`。

    `permission_profile=None` 表示 auto：由 `resolve_permission_profile` 推断，
    并在「看起来是用户级安装 + 网络被禁」时自动改用 `user-install`。
    """
    requested = _normalize_profile(permission_profile)
    violation = (
        sandbox.audit_command(
            command, cwd, capability_grant=capability_grant)
        if requested is None
        else sandbox.audit_command(
            command, cwd, permission_profile=requested,
            capability_grant=capability_grant,
        )
    )
    auto_switched = False
    if (
        violation
        and requested is None
        and auto_user_install
        and "网络已禁用" in violation
        and getattr(sandbox, "allow_user_install", False)
        and looks_like_user_install(command)
    ):
        retry_violation = sandbox.audit_command(
            command,
            cwd,
            permission_profile="user-install",
            capability_grant=capability_grant,
        )
        if retry_violation is None:
            requested = "user-install"
            violation = None
            auto_switched = True
            if on_auto_user_install is not None:
                await on_auto_user_install()
    if violation:
        if (
            requested is None
            and "网络已禁用" in violation
            and any(
                marker in command.lower()
                for marker in _USER_INSTALL_HINT_MARKERS
            )
        ):
            violation += (
                "；如果这是用户级安装，请重试并设置 "
                "sandbox_permission=\"user-install\""
            )
        raise SandboxCommandDenied(
            violation,
            stage="audit",
            suggested_permission=(
                "user-install" if "user-install" in violation else None),
        )
    return AuditedShellCommand(
        command=command,
        cwd=cwd,
        permission_profile=requested,
        capability_grant=capability_grant,
        auto_user_install=auto_switched,
    )


def wrap_shell_command(
    sandbox: ExecutionSandbox,
    audited: AuditedShellCommand,
    *,
    extra_env: Optional[Mapping[str, str]] = None,
) -> SandboxedCommand:
    """把已审计命令包装成后端 argv/env/process_kwargs。"""
    try:
        if audited.permission_profile is None:
            return sandbox.prepare_shell(
                audited.command,
                audited.cwd,
                capability_grant=audited.capability_grant,
                extra_env=extra_env,
            )
        return sandbox.prepare_shell(
            audited.command,
            audited.cwd,
            permission_profile=audited.permission_profile,
            capability_grant=audited.capability_grant,
            extra_env=extra_env,
        )
    except SandboxError as exc:
        raise SandboxCommandDenied(str(exc), stage="prepare") from exc


async def prepare_checked_shell(
    sandbox: ExecutionSandbox,
    command: str,
    cwd: Path,
    *,
    permission_profile: Optional[str] = None,
    capability_grant: Optional[TaskCapabilityGrant] = None,
    extra_env: Optional[Mapping[str, str]] = None,
    auto_user_install: bool = True,
    on_auto_user_install: Optional[Callable[[], Awaitable[None]]] = None,
) -> CheckedCommand:
    """审计 + 包装的一步式入口（调用方无需在中间签发凭据时使用）。"""
    audited = await audit_shell_command(
        sandbox,
        command,
        cwd,
        permission_profile=permission_profile,
        capability_grant=capability_grant,
        auto_user_install=auto_user_install,
        on_auto_user_install=on_auto_user_install,
    )
    return CheckedCommand(
        prepared=wrap_shell_command(
            sandbox, audited, extra_env=extra_env),
        auto_user_install=audited.auto_user_install,
    )
