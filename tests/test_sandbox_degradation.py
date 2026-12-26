"""Phase 3 / G1: sandbox degradation must be visible, explicit failure stays fail-closed."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import krelcode.doctor as doctor
import krelcode.execution.safety.sandbox as sandbox_module
from types import SimpleNamespace

from krelcode.scheduling.bootstrap.composition.security import announce_sandbox_degradation, build_execution_sandbox
from krelcode.core.process import ProcessPlatform
from krelcode.core.events import EventBus, SandboxDegraded
from krelcode.execution.safety.sandbox import ExecutionSandbox, SandboxError
from krelcode.execution.safety.sandbox_degradation import degradation_notice, degradation_reason, is_degraded


def _degraded_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ExecutionSandbox:
    monkeypatch.setattr(
        sandbox_module,
        "_detect_backend",
        lambda requested, platform=None: "static",
    )
    return ExecutionSandbox(tmp_path, backend="auto")


def test_auto_fallback_marks_degraded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = _degraded_sandbox(tmp_path, monkeypatch)

    assert sandbox.requested_backend == "auto"
    assert sandbox.backend == "static"
    assert is_degraded(sandbox) is True
    assert "无文件/网络隔离" in degradation_reason(sandbox)

    notice = degradation_notice(sandbox)
    assert "requested=auto" in notice
    assert "effective=static" in notice
    assert "已降级" in notice


def test_explicit_backend_failure_is_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox_module._detect_backend.cache_clear()
    monkeypatch.setattr(sandbox_module.shutil, "which", lambda _name: None)

    with pytest.raises(SandboxError) as caught:
        sandbox_module._detect_backend("bubblewrap", "linux")

    message = str(caught.value)
    assert "bubblewrap" in message
    assert "Linux" in message or "用户命名空间" in message


def test_degradation_event_is_emitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = _degraded_sandbox(tmp_path, monkeypatch)
    bus = EventBus()
    events: list[object] = []
    logs: list[str] = []
    bus.subscribe(events.append)

    async def scenario() -> bool:
        return await announce_sandbox_degradation(bus, sandbox)

    changed = asyncio.run(scenario())

    assert changed is True
    assert logs == []
    assert len(events) == 1
    event = events[0]
    assert isinstance(event, SandboxDegraded)
    assert event.requested_backend == "auto"
    assert event.effective_backend == "static"
    assert "无文件/网络隔离" in event.reason


def test_no_degradation_is_silent(tmp_path: Path) -> None:
    sandbox = ExecutionSandbox(tmp_path, backend="static")
    assert is_degraded(sandbox) is False
    assert degradation_reason(sandbox) == ""
    assert degradation_notice(sandbox) == ""

    bus = EventBus()
    events: list[object] = []
    logs: list[str] = []
    bus.subscribe(events.append)

    async def scenario() -> bool:
        return await announce_sandbox_degradation(bus, sandbox)

    assert asyncio.run(scenario()) is False
    assert events == []


def test_doctor_reports_degradation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _degraded_sandbox(tmp_path, monkeypatch)

    result = doctor.check_sandbox({"sandbox": {}})

    assert result.status == doctor.STATUS_WARN
    assert "已降级" in result.detail
    assert "requested=auto" in result.detail


def test_windows_reason_declares_os_isolation_unsupported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sandbox_module,
        "_detect_backend",
        lambda requested, platform=None: "static",
    )
    windows = ProcessPlatform(
        family="windows",
        system="Windows",
        shell="cmd.exe",
        shell_args=("/c",),
        shell_dialect="cmd",
    )
    sandbox = ExecutionSandbox(tmp_path, backend="auto", process_platform=windows)

    reason = degradation_reason(sandbox)

    assert "Windows" in reason
    # Windows 已不受支持：文案只承诺 static 审计，不再宣称 AppContainer 后端。
    assert "AppContainer" not in reason
    assert "不在受支持范围" in reason
    assert "require_os_isolation" in reason


def test_require_os_isolation_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sandbox_module,
        "_detect_backend",
        lambda requested, platform=None: "static",
    )
    args = SimpleNamespace(
        no_sandbox=False,
        sandbox_backend="auto",
        sandbox_network=None,
    )

    with pytest.raises(SandboxError, match="OS 级沙箱隔离"):
        build_execution_sandbox(
            args,
            {"sandbox": {"require_os_isolation": True}},
            tmp_path,
        )


def test_require_os_isolation_is_opt_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sandbox_module,
        "_detect_backend",
        lambda requested, platform=None: "static",
    )
    args = SimpleNamespace(
        no_sandbox=False,
        sandbox_backend="auto",
        sandbox_network=None,
    )

    sandbox = build_execution_sandbox(args, {"sandbox": {}}, tmp_path)

    assert sandbox is not None
    assert is_degraded(sandbox)
