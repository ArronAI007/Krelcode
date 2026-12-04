"""AppContainer backend: fail-closed off Windows, real isolation on Windows.

The Windows integration tests only run when ``KRELCODE_TEST_APPCONTAINER=1``;
CI enables that on windows-latest. Non-Windows lanes verify the refusal path so
a mac/linux build can never silently claim AppContainer isolation.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from krelcode.bootstrap.composition.security import build_execution_sandbox
from krelcode.safety.appcontainer_sandbox import AppContainerSandbox
from krelcode.safety.appcontainer_win import available, launcher_argv
from krelcode.safety.sandbox import SandboxError
from krelcode.safety.sandbox_degradation import is_degraded

WINDOWS = sys.platform == "win32"
ENABLED = WINDOWS and os.environ.get("KRELCODE_TEST_APPCONTAINER") == "1"


def test_appcontainer_never_available_off_windows() -> None:
    if WINDOWS:
        pytest.skip("Windows 上由集成测试覆盖")
    assert available() is False
    with pytest.raises(SandboxError, match="AppContainer"):
        AppContainerSandbox(Path.cwd())


def test_builder_rejects_appcontainer_off_windows(tmp_path: Path) -> None:
    if WINDOWS:
        pytest.skip("Windows 上由集成测试覆盖")
    args = SimpleNamespace(
        no_sandbox=False,
        sandbox_backend="appcontainer",
        sandbox_network=None,
    )
    with pytest.raises(SandboxError, match="AppContainer"):
        build_execution_sandbox(args, {}, tmp_path)


@pytest.mark.skipif(not ENABLED, reason="set KRELCODE_TEST_APPCONTAINER=1 on Windows")
def test_appcontainer_capabilities_claim_os_isolation(tmp_path: Path) -> None:
    sandbox = AppContainerSandbox(tmp_path)

    capabilities = sandbox.capabilities

    assert capabilities.backend == "appcontainer"
    assert capabilities.filesystem_isolation is True
    assert capabilities.network_isolation is True
    assert sandbox.requested_backend == "appcontainer"
    assert is_degraded(sandbox) is False


@pytest.mark.skipif(not ENABLED, reason="set KRELCODE_TEST_APPCONTAINER=1 on Windows")
def test_appcontainer_runs_command_in_workspace(tmp_path: Path) -> None:
    sandbox = AppContainerSandbox(tmp_path)
    prepared = sandbox.prepare_shell(
        "echo appcontainer-ok>inside.txt", tmp_path)

    completed = subprocess.run(
        prepared.argv,
        cwd=tmp_path,
        env=prepared.env,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=120,
    )

    assert completed.returncode == 0, completed.stderr
    content = (tmp_path / "inside.txt").read_text(encoding="utf-8", errors="replace")
    assert "appcontainer-ok" in content


def test_launcher_argv_uses_dedicated_module(tmp_path: Path) -> None:
    argv = launcher_argv(
        ["cmd", "/c", "echo", "hi"],
        workspace=tmp_path,
        cwd=tmp_path,
    )

    assert "-m" in argv
    assert argv[argv.index("-m") + 1] == "krelcode.safety.appcontainer_launcher"
    assert argv[-4:] == ["cmd", "/c", "echo", "hi"]
