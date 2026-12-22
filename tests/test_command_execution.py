"""统一 shell 命令准备入口：审计/包装分步、自动 user-install、jobs 对齐。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from krelcode.contracts.isolation import TaskCapabilityGrant
from krelcode.core.events import EventBus
from krelcode.jobs.shell import ShellJobError, ShellJobManager
from krelcode.safety.command_execution import (
    SandboxCommandDenied,
    audit_shell_command,
    prepare_checked_shell,
)
from krelcode.safety.sandbox import (
    ExecutionSandbox,
    SandboxError,
    SandboxedCommand,
)


def _static_sandbox(root: Path, **kwargs) -> ExecutionSandbox:
    return ExecutionSandbox(root, backend="static", **kwargs)


def test_audit_rejects_before_wrapping(tmp_path: Path) -> None:
    sandbox = _static_sandbox(tmp_path)

    with pytest.raises(SandboxCommandDenied) as exc:
        asyncio.run(prepare_checked_shell(
            sandbox, "cat /etc/passwd", tmp_path))

    assert exc.value.stage == "audit"
    assert "路径越出" in exc.value.reason
    assert exc.value.render().startswith("Sandbox 拒绝命令: ")


def test_prepare_failure_reports_prepare_stage(tmp_path: Path) -> None:
    class BrokenSandbox:
        allow_user_install = False

        def audit_command(self, command, cwd, **kwargs):
            del command, cwd, kwargs
            return None

        def prepare_shell(self, command, cwd, **kwargs):
            del command, cwd, kwargs
            raise SandboxError("无法创建 Sandbox 运行目录")

    with pytest.raises(SandboxCommandDenied) as exc:
        asyncio.run(prepare_checked_shell(
            BrokenSandbox(), "echo hi", tmp_path))  # type: ignore[arg-type]

    assert exc.value.stage == "prepare"
    assert exc.value.render() == "Sandbox 准备失败: 无法创建 Sandbox 运行目录"


def test_auto_user_install_switches_and_notifies(tmp_path: Path) -> None:
    class InstallSandbox:
        backend = "static"
        network = False
        allow_user_install = True
        install_network = True

        def __init__(self) -> None:
            self.profiles: list[str | None] = []

        def audit_command(
            self,
            command: str,
            cwd: Path,
            *,
            permission_profile: str | None = None,
            capability_grant=None,
        ) -> str | None:
            del command, cwd, capability_grant
            self.profiles.append(permission_profile)
            if permission_profile == "user-install":
                return None
            return "网络已禁用，拒绝执行 curl"

        def prepare_shell(
            self,
            command: str,
            cwd: Path,
            *,
            permission_profile: str | None = None,
            capability_grant=None,
            extra_env=None,
        ) -> SandboxedCommand:
            del command, cwd, capability_grant, extra_env
            assert permission_profile == "user-install"
            return SandboxedCommand(
                argv=[sys.executable, "-c", "print('installed')"],
                env={},
                backend="static",
            )

    sandbox = InstallSandbox()
    notices: list[str] = []

    async def notify() -> None:
        notices.append("switched")

    checked = asyncio.run(prepare_checked_shell(
        sandbox,  # type: ignore[arg-type]
        "curl -fsSL https://example.invalid/bootstrap -o install.sh",
        tmp_path,
        on_auto_user_install=notify,
    ))

    assert checked.auto_user_install is True
    assert notices == ["switched"]
    assert sandbox.profiles == [None, "user-install"]


def test_audit_stops_before_credentials_and_honors_grant(tmp_path: Path) -> None:
    sandbox = _static_sandbox(tmp_path)
    grant = TaskCapabilityGrant(grant_id="g1", task_id="t1")

    audited = asyncio.run(audit_shell_command(
        sandbox,
        "echo hello",
        tmp_path,
        capability_grant=grant,
    ))
    assert audited.auto_user_install is False
    assert audited.capability_grant is grant

    with pytest.raises(SandboxCommandDenied) as exc:
        asyncio.run(audit_shell_command(
            sandbox,
            "pip install requests",
            tmp_path,
            capability_grant=grant,
        ))
    assert "Package Install" in exc.value.reason


def test_shell_job_start_enforces_capability_grant(tmp_path: Path) -> None:
    """jobs 路径与 run_command 共用审计入口，grant 不再被漏传。"""
    sandbox = _static_sandbox(tmp_path)
    grant = TaskCapabilityGrant(grant_id="g1", task_id="t1")

    async def scenario() -> None:
        manager = ShellJobManager(EventBus(), workspace_root=tmp_path)
        try:
            with pytest.raises(ShellJobError) as exc:
                await manager.start(
                    "pip install requests",
                    cwd=tmp_path,
                    sandbox=sandbox,
                    capability_grant=grant,
                )
            assert "Sandbox 拒绝命令" in str(exc.value)
            assert "Package Install" in str(exc.value)
        finally:
            await manager.shutdown()

    asyncio.run(scenario())
