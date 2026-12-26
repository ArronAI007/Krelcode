"""已删除的 AppContainer 后端：显式选择必须失败并说明原因。

Windows 支持已移除（docs/windows-test-portability.md）。历史上 `appcontainer` 后端
保留为"历史实现"，代价是 600+ 行在受支持平台上永不执行的代码，以及"以为开了隔离，
其实只做了静态审计"的误导风险。删除后，显式选择它必须得到可操作的错误。
"""

from __future__ import annotations

import argparse
import importlib
from pathlib import Path

import pytest

from krelcode.scheduling.bootstrap.composition.security import build_execution_sandbox
from krelcode.doctor import STATUS_FAIL, check_sandbox
from krelcode.execution.safety.sandbox import SandboxError
from krelcode.execution.safety.sandbox_degradation import removed_backend_reason


@pytest.mark.parametrize("module", [
    "krelcode.execution.safety.appcontainer_win",
    "krelcode.execution.safety.appcontainer_launcher",
    "krelcode.execution.safety.appcontainer_sandbox",
])
def test_appcontainer_modules_are_gone(module: str) -> None:
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(module)


def test_removed_backend_reason_points_at_supported_backends() -> None:
    reason = removed_backend_reason("AppContainer")
    assert "appcontainer" in reason
    assert "seatbelt" in reason and "bubblewrap" in reason
    assert removed_backend_reason("seatbelt") == ""


def test_builder_rejects_appcontainer(tmp_path: Path) -> None:
    args = argparse.Namespace()
    with pytest.raises(SandboxError, match="appcontainer"):
        build_execution_sandbox(
            args,
            {"sandbox": {"backend": "appcontainer"}},
            tmp_path,
        )


def test_doctor_reports_appcontainer_as_removed() -> None:
    result = check_sandbox({"sandbox": {"backend": "appcontainer"}})
    assert result.status == STATUS_FAIL
    assert "appcontainer" in result.detail
