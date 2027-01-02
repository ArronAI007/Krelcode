"""Task-scoped persistent container session contracts and argv builders."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from krelcode.contracts.environment import (
    ContainerSessionPolicy,
    ContainerSessionRef,
    ContainerSessionState,
    EnvironmentContract,
    EnvironmentImage,
    EnvironmentKind,
    NetworkMode,
    NetworkPolicy,
    container_session_policy_for,
    stale_container_sessions,
)
from krelcode.contracts.environment_api import EnvironmentExecRequest
from krelcode.contracts.governance import SandboxResourceLimits
from krelcode.core.process import current_process_platform
from krelcode.execution.safety.sandbox import ExecutionSandbox
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.builtin.run_command import RunCommandTool
from krelcode.execution.safety.sandbox_runtime import (
    ContainerRunResult,
    ContainerSessionError,
    ContainerSessionManager,
    SandboxRuntimePolicy,
)
from krelcode.scheduling.runtime.environment.api_support import (
    execute_container_if_needed,
)


def _contract() -> EnvironmentContract:
    return EnvironmentContract(
        environment_id="container-task",
        kind=EnvironmentKind.CONTAINER,
        image=EnvironmentImage(
            reference="python:3.12-slim", digest="sha256:" + "a" * 64),
        network=NetworkPolicy(
            mode=NetworkMode.DENY, require_enforcement=False),
        metadata={"container_workspace_mount": "/workspace"},
    )


def test_task_container_policy_is_deterministic_and_retains_failure_volume() -> None:
    contract = _contract()
    first = container_session_policy_for(
        contract, task_id="task-1", session_id="session-1", enabled=True)
    same = container_session_policy_for(
        contract, task_id="task-1", session_id="other", enabled=True)
    other = container_session_policy_for(
        contract, task_id="task-2", session_id="session-1", enabled=True)
    assert first.container_name == same.container_name
    assert first.workspace_volume == same.workspace_volume
    assert first.container_name != other.container_name
    assert first.workspace_volume != other.workspace_volume
    assert first.workspace_mount == "/workspace"
    assert first.image_reference == "python:3.12-slim"
    assert first.image_digest == "sha256:" + "a" * 64
    assert first.remove_on_success is True
    assert first.retain_on_failure is True
    assert first.read_only_rootfs is True
    assert first.metadata["task_id"] == "task-1"
    assert first.metadata["session_id"] == "session-1"


def test_container_session_ref_round_trip() -> None:
    ref = ContainerSessionRef(
        session_id="c-session-1",
        environment_id="env-1",
        container_name="krelcode-abc",
        workspace_volume="krelcode-ws-abc",
        workspace_mount="/workspace",
        image_reference="python:3.12-slim",
        image_digest="sha256:" + "b" * 64,
        state=ContainerSessionState.RETAINED,
        task_id="task-1",
        metadata={"crash": True},
    )
    restored = ContainerSessionRef.from_mapping(ref.to_dict())
    assert restored.state is ContainerSessionState.RETAINED
    assert restored.container_name == "krelcode-abc"
    assert restored.workspace_volume == "krelcode-ws-abc"
    assert restored.metadata["crash"] is True


def test_persistent_container_argv_builders(monkeypatch) -> None:
    monkeypatch.setattr(
        "krelcode.execution.safety.sandbox_runtime.shutil.which",
        lambda name: "/usr/bin/docker" if name == "docker" else None,
    )
    policy = ContainerSessionPolicy(
        enabled=True,
        container_name="krelcode-task-1",
        workspace_volume="krelcode-ws-task-1",
        workspace_mount="/workspace",
        image_reference="python:3.12-slim",
        metadata={"task_id": "task-1", "session_id": "session-1"},
    )
    runtime = SandboxRuntimePolicy(
        SandboxResourceLimits(
            cpu_seconds=5,
            memory_mb=128,
            storage_mb=10,
            process_limit=16,
        ),
        container_image="python:3.12-slim",
    )
    platform = current_process_platform()
    run = runtime.container_session_run_argv(
        policy,
        platform=platform,
        network_allowed=False,
        labels={"krelcode.test": "1"},
    )
    run_text = " ".join(run)
    assert run[:2] == ["/usr/bin/docker", "run"]
    assert "--detach" in run and "--rm" not in run
    assert "--name krelcode-task-1" in run_text
    assert "--volume krelcode-ws-task-1:/workspace:rw" in run_text
    assert "--read-only" in run
    assert "--cap-drop ALL" in run_text
    assert "--security-opt no-new-privileges" in run_text
    assert "--network none" in run_text
    assert "--memory 128m" in run_text
    assert "--pids-limit 16" in run_text
    assert "--ulimit cpu=5" in run_text
    assert "--label krelcode.managed=true" in run_text
    assert "--label krelcode.task_id=task-1" in run_text
    assert "--label krelcode.test=1" in run_text
    assert run[-2:] == ["sleep", "infinity"]

    exec_argv = runtime.container_session_exec_argv(
        "krelcode-task-1", ["/bin/true"], cwd="/workspace",
        platform=platform)
    assert exec_argv[:3] == ["/usr/bin/docker", "exec", "--workdir"]
    assert "krelcode-task-1" in exec_argv
    assert exec_argv[-1] == "/bin/true"

    cleanup = runtime.container_session_cleanup_argv(
        "krelcode-task-1", "krelcode-ws-task-1")
    assert cleanup == [["/usr/bin/docker", "rm", "-f", "krelcode-task-1"]]
    with_volume = runtime.container_session_cleanup_argv(
        "krelcode-task-1", "krelcode-ws-task-1", remove_volume=True)
    assert with_volume[-1] == [
        "/usr/bin/docker", "volume", "rm", "krelcode-ws-task-1"]
    assert runtime.container_session_inspect_argv("krelcode-task-1") == [
        "/usr/bin/docker", "inspect", "krelcode-task-1"]


def test_disabled_or_incomplete_container_session_rejected() -> None:
    runtime = SandboxRuntimePolicy(SandboxResourceLimits())
    with pytest.raises(ValueError, match="未启用"):
        runtime.container_session_run_argv(
            ContainerSessionPolicy(), platform=current_process_platform())
    with pytest.raises(ValueError, match="缺少"):
        runtime.container_session_run_argv(
            ContainerSessionPolicy(
                enabled=True, container_name="only-name"),
            platform=current_process_platform())
    with pytest.raises(ValueError, match="不能为空"):
        runtime.container_session_exec_argv(
            "", ["true"], platform=current_process_platform())


def test_container_session_manager_lifecycle_and_volume_retention(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "krelcode.execution.safety.sandbox_runtime.shutil.which",
        lambda name: "/usr/bin/docker" if name == "docker" else None,
    )
    calls: list[tuple[list[str], float]] = []

    def fake_runner(argv, timeout):
        calls.append((list(argv), timeout))
        if argv[1:2] == ["run"]:
            return ContainerRunResult(0, stdout="container-id-1\n")
        if argv[1:2] == ["exec"]:
            return ContainerRunResult(0, stdout="exec-output\n")
        return ContainerRunResult(0)

    manager = ContainerSessionManager(
        SandboxRuntimePolicy(SandboxResourceLimits(memory_mb=64)),
        runner=fake_runner,
    )
    policy = ContainerSessionPolicy(
        enabled=True,
        container_name="krelcode-task-1",
        workspace_volume="krelcode-ws-task-1",
        workspace_mount="/workspace",
        image_reference="python:3.12-slim",
        metadata={"task_id": "task-1", "session_id": "session-1"},
    )
    ref = manager.start(
        policy, environment_id="env-1", labels={"krelcode.test": "1"})
    assert ref.container_name == "krelcode-task-1"
    assert ref.workspace_volume == "krelcode-ws-task-1"
    assert ref.task_id == "task-1"
    assert ref.state.value == "running"
    assert ref.metadata["container_id"] == "container-id-1"
    assert calls[0][0][:2] == ["/usr/bin/docker", "run"]
    assert "--detach" in calls[0][0]
    assert "--rm" not in calls[0][0]

    output = manager.exec(ref, ["python", "-V"])
    assert output.stdout == "exec-output\n"
    assert calls[1][0][:2] == ["/usr/bin/docker", "exec"]
    assert calls[1][0][-2:] == ["python", "-V"]

    cleanup = manager.cleanup(ref)
    assert len(cleanup) == 1
    assert calls[2][0] == [
        "/usr/bin/docker", "rm", "-f", "krelcode-task-1"]
    remove_both = manager.cleanup(ref, remove_volume=True)
    assert len(remove_both) == 2
    assert calls[3][0] == [
        "/usr/bin/docker", "rm", "-f", "krelcode-task-1"]
    assert calls[4][0] == [
        "/usr/bin/docker", "volume", "rm", "krelcode-ws-task-1"]


def test_container_session_manager_reports_start_failure(monkeypatch) -> None:
    monkeypatch.setattr(
        "krelcode.execution.safety.sandbox_runtime.shutil.which",
        lambda name: "/usr/bin/docker" if name == "docker" else None,
    )
    manager = ContainerSessionManager(
        SandboxRuntimePolicy(SandboxResourceLimits()),
        runner=lambda argv, timeout: ContainerRunResult(
            125, stderr="daemon unavailable"),
    )
    policy = ContainerSessionPolicy(
        enabled=True,
        container_name="krelcode-task-x",
        workspace_volume="krelcode-ws-x",
        workspace_mount="/workspace",
    )
    with pytest.raises(ContainerSessionError, match="start failed"):
        manager.start(policy)


def test_environment_api_execute_uses_container_session(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    subdir = workspace / "pkg"
    subdir.mkdir(parents=True)
    calls: list[tuple[object, list[str], str, float, object]] = []

    class FakeManager:
        def exec(self, ref, argv, *, cwd=None, timeout=None, env=None):
            calls.append((ref, list(argv), str(cwd), float(timeout), dict(env or {})))
            return ContainerRunResult(0, stdout="container-ok\n")

    ref = ContainerSessionRef(
        session_id="s1",
        environment_id="env-1",
        container_name="krelcode-task-1",
        workspace_volume="krelcode-ws-1",
        workspace_mount="/workspace",
        state=ContainerSessionState.RUNNING,
    )
    events: list[tuple[str, str, dict[str, object]]] = []

    def record_event(environment_id, event_type, payload):
        events.append((environment_id, event_type, dict(payload)))
        return SimpleNamespace(event_cursor=9)

    api = SimpleNamespace(
        pool=SimpleNamespace(lifecycle=SimpleNamespace(
            container_sessions=FakeManager())),
        _record_event=record_event,
    )
    lease = SimpleNamespace(metadata={"container_session": ref.to_dict()})
    request = EnvironmentExecRequest(
        command="pytest -q", cwd="pkg", timeout_seconds=12.0,
        env={"PYTHONUNBUFFERED": "1"})
    result = asyncio.run(execute_container_if_needed(
        api, "env-1", lease, request, workspace, subdir))
    assert result is not None
    assert result.exit_code == 0
    assert result.stdout == "container-ok\n"
    assert result.event_cursor == 9
    assert result.metadata["runtime"] == "container"
    assert result.metadata["container_cwd"] == "/workspace/pkg"
    assert calls[0][1] == ["/bin/sh", "-lc", "pytest -q"]
    assert calls[0][2] == "/workspace/pkg"
    assert calls[0][3] == 12.0
    assert calls[0][4] == {"PYTHONUNBUFFERED": "1"}
    assert events[-1][1] == "environment.executed"


def test_run_command_uses_container_session_when_attached(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "sub").mkdir(parents=True)
    calls: list[tuple[object, list[str], str, float, object]] = []

    class FakeManager:
        def exec(self, ref, argv, *, cwd=None, timeout=None, env=None):
            calls.append((ref, list(argv), str(cwd), float(timeout), env))
            return ContainerRunResult(0, stdout="container ok\n")

    ref = ContainerSessionRef(
        session_id="s1",
        environment_id="env-1",
        container_name="krelcode-task-1",
        workspace_volume="krelcode-ws-1",
        workspace_mount="/workspace",
        state=ContainerSessionState.RUNNING,
    )
    ctx = ToolContext(
        workspace_root=workspace,
        sandbox=ExecutionSandbox(workspace, backend="static"),
        sandbox_enabled=True,
        container_session=ref.to_dict(),
        container_session_manager=FakeManager(),
    )
    result = asyncio.run(RunCommandTool().execute(
        {"command": "echo hi", "cwd": "sub", "timeout": 10}, ctx))
    assert result.is_error is False
    assert "exit_code: 0" in result.content
    assert "container ok" in result.content
    assert result.data["sandbox_backend"] == "container-session"
    assert result.data["container_cwd"] == "/workspace/sub"
    assert calls[0][1] == ["/bin/sh", "-lc", "echo hi"]
    assert calls[0][2] == "/workspace/sub"
    assert calls[0][3] == 10.0


def test_container_session_ensure_resumes_or_recreates(monkeypatch) -> None:
    monkeypatch.setattr(
        "krelcode.execution.safety.sandbox_runtime.shutil.which",
        lambda name: "/usr/bin/docker" if name == "docker" else None,
    )
    calls: list[list[str]] = []
    inspect_exit = {"code": 0}

    def runner(argv, timeout):
        calls.append(list(argv))
        if argv[1:2] == ["inspect"]:
            return ContainerRunResult(inspect_exit["code"])
        if argv[1:2] == ["start"]:
            return ContainerRunResult(0)
        if argv[1:2] == ["run"]:
            return ContainerRunResult(0, stdout="new-container-id\n")
        return ContainerRunResult(0)

    manager = ContainerSessionManager(
        SandboxRuntimePolicy(SandboxResourceLimits()), runner=runner)
    policy = ContainerSessionPolicy(
        enabled=True,
        container_name="krel-ensure",
        workspace_volume="krel-ws-ensure",
        workspace_mount="/workspace",
    )
    ref = ContainerSessionRef(
        session_id="s1",
        environment_id="env-1",
        container_name="krel-ensure",
        workspace_volume="krel-ws-ensure",
        workspace_mount="/workspace",
        state=ContainerSessionState.RETAINED,
    )
    resumed = manager.ensure(policy, ref)
    assert resumed.state is ContainerSessionState.RUNNING
    assert calls[0][:2] == ["/usr/bin/docker", "inspect"]
    assert calls[1][:2] == ["/usr/bin/docker", "start"]
    assert not any(argv[1:2] == ["run"] for argv in calls)

    calls.clear()
    inspect_exit["code"] = 1
    recreated = manager.ensure(policy, ref)
    assert recreated.state is ContainerSessionState.RUNNING
    assert recreated.metadata["container_id"] == "new-container-id"
    assert calls[0][:2] == ["/usr/bin/docker", "inspect"]
    assert calls[1][:2] == ["/usr/bin/docker", "run"]


def test_container_session_sweep_orphans_respects_active_and_retention(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "krelcode.execution.safety.sandbox_runtime.shutil.which",
        lambda name: "/usr/bin/docker" if name == "docker" else None,
    )
    calls: list[list[str]] = []

    def runner(argv, timeout):
        calls.append(list(argv))
        return ContainerRunResult(0)

    manager = ContainerSessionManager(
        SandboxRuntimePolicy(SandboxResourceLimits()), runner=runner)
    old = 1_000.0
    now = old + 8 * 86_400
    stale = ContainerSessionRef(
        session_id="old",
        environment_id="env-old",
        container_name="krel-old",
        workspace_volume="krel-ws-old",
        workspace_mount="/workspace",
        state=ContainerSessionState.RETAINED,
        created_at=old,
        last_seen_at=old,
    )
    active = ContainerSessionRef(
        session_id="active",
        environment_id="env-active",
        container_name="krel-active",
        workspace_volume="krel-ws-active",
        workspace_mount="/workspace",
        state=ContainerSessionState.RETAINED,
        created_at=old,
        last_seen_at=old,
    )
    running = ContainerSessionRef(
        session_id="running",
        environment_id="env-running",
        container_name="krel-running",
        workspace_volume="krel-ws-running",
        workspace_mount="/workspace",
        state=ContainerSessionState.RUNNING,
        created_at=old,
        last_seen_at=old,
    )
    candidates = stale_container_sessions(
        (stale, active, running),
        active_session_ids=("active",),
        now=now,
    )
    assert [item.session_id for item in candidates] == ["old"]
    cleaned = manager.sweep_orphans(
        (stale, active, running),
        active_session_ids=("active",),
        now=now,
    )
    assert cleaned == ("old",)
    assert calls == [["/usr/bin/docker", "rm", "-f", "krel-old"]]


def test_container_digest_pin_and_verification(monkeypatch, tmp_path) -> None:
    from krelcode.execution.safety.sandbox_runtime import (
        ContainerRunResult,
        ContainerSessionManager,
        SandboxRuntimePolicy,
    )

    digest = "sha256:" + "a" * 64
    monkeypatch.setattr(
        "krelcode.execution.safety.sandbox_runtime.shutil.which",
        lambda name: "/usr/bin/docker" if name == "docker" else None,
    )
    runtime = SandboxRuntimePolicy(SandboxResourceLimits(memory_mb=128))
    policy = ContainerSessionPolicy(
        enabled=True, container_name="krelcode-digest",
        workspace_volume="krelcode-ws-digest", workspace_mount="/workspace",
        image_reference="python:3.12-slim", image_digest=digest,
    )
    run = runtime.container_session_run_argv(
        policy, platform=current_process_platform())
    assert f"python:3.12-slim@{digest}" in run
    calls: list[list[str]] = []

    def fake_runner(argv, timeout):
        calls.append(list(argv))
        if argv[1:3] == ["image", "inspect"]:
            return ContainerRunResult(0, stdout=f"sha256:11111 ['python@sha256:...', '{digest}']\n")
        if argv[1:2] == ["run"]:
            return ContainerRunResult(0, stdout="cid-1\n")
        return ContainerRunResult(0)

    manager = ContainerSessionManager(runtime, runner=fake_runner)
    ref = manager.start(policy, environment_id="env-digest")
    assert ref.image_digest == digest
    assert calls[0][1:3] == ["image", "inspect"]
    assert calls[1][1:2] == ["run"]

    bad_policy = ContainerSessionPolicy(
        enabled=True, container_name="krelcode-digest-2",
        workspace_volume="krelcode-ws-digest-2", workspace_mount="/workspace",
        image_reference="python:3.12-slim", image_digest="sha256:" + "b" * 64,
    )
    with pytest.raises(ValueError, match="digest 不匹配"):
        manager.start(bad_policy)
    with pytest.raises(ValueError, match="格式非法"):
        runtime.container_session_run_argv(
            ContainerSessionPolicy(
                enabled=True, container_name="c", workspace_volume="v",
                workspace_mount="/workspace", image_reference="img",
                image_digest="bad"),
            platform=current_process_platform())


def test_container_file_api_artifact_export_and_event_sink(monkeypatch, tmp_path) -> None:
    from krelcode.execution.safety.sandbox_runtime import (
        ContainerRunResult,
        ContainerSessionManager,
        SandboxRuntimePolicy,
    )

    monkeypatch.setattr(
        "krelcode.execution.safety.sandbox_runtime.shutil.which",
        lambda name: "/usr/bin/docker" if name == "docker" else None,
    )
    calls: list[list[str]] = []
    events: list[dict[str, object]] = []

    def fake_runner(argv, timeout):
        calls.append(list(argv))
        if argv[1:2] == ["run"]:
            return ContainerRunResult(0, stdout="cid-1\n")
        if argv[1:2] == ["exec"] and "cat" in argv:
            return ContainerRunResult(0, stdout="hello-from-container\n")
        return ContainerRunResult(0)

    manager = ContainerSessionManager(
        SandboxRuntimePolicy(SandboxResourceLimits()),
        runner=fake_runner, event_sink=events.append)
    policy = ContainerSessionPolicy(
        enabled=True, container_name="krelcode-files",
        workspace_volume="krelcode-ws-files", workspace_mount="/workspace",
        image_reference="python:3.12-slim",
    )
    ref = manager.start(policy)
    assert manager.read_file(ref, "/workspace/a.txt") == "hello-from-container\n"
    manager.write_file(ref, "/workspace/b.txt", "payload")
    target = manager.export_artifact(
        ref, "/workspace/out.txt", tmp_path / "exported.txt")
    assert target == (tmp_path / "exported.txt").resolve()
    manager.cleanup(ref, remove_volume=True)
    assert any(call[1:3] == ["cp", "krelcode-files:/workspace/out.txt"] for call in calls)
    types = [str(item.get("event_type")) for item in events]
    assert "container.started" in types
    assert "container.exec" in types
    assert "container.artifact_exported" in types
    assert "container.cleaned_up" in types


def test_container_repair_executor_runs_candidate_and_validates(tmp_path) -> None:
    import json
    from pathlib import Path

    from krelcode.contracts.environment import ContainerSessionRef, ContainerSessionState
    from krelcode.execution.safety.sandbox_runtime import ContainerRunResult
    from krelcode.interfaces.webui import DiagnosisService
    from krelcode.scheduling.runtime.environment.workspace import ContainerRepairExecutor

    (tmp_path / "app.py").write_text("value = 1\n", encoding="utf-8")
    candidate_events = [
        {"sequence": 1, "name": "run_started", "kind": "run", "payload": {"input": "fix"}},
        {"sequence": 2, "name": "acceptance_evaluated", "kind": "run",
         "payload": {"acceptance": {"passed": True, "status": "passed"}}},
        {"sequence": 3, "name": "run_finished", "kind": "run", "payload": {}},
    ]
    calls: list[object] = []

    class FakeManager:
        def start(self, policy, **kwargs):
            calls.append(("start", policy.container_name, policy.workspace_bind_source))
            return ContainerSessionRef(
                session_id="repair-s", environment_id="env-r",
                container_name=policy.container_name,
                workspace_volume=policy.workspace_volume,
                workspace_bind_source=policy.workspace_bind_source,
                workspace_mount="/workspace",
                image_reference=policy.image_reference,
                image_digest=policy.image_digest,
                state=ContainerSessionState.RUNNING,
                metadata={"container_id": "cid-r"},
            )
        def exec(self, ref, argv, **kwargs):
            calls.append(("exec", list(argv)))
            return ContainerRunResult(0, stdout="validation ok\n")
        def read_file(self, ref, path, **kwargs):
            return "\n".join(json.dumps(item) for item in candidate_events) + "\n"
        def cleanup(self, ref, **kwargs):
            calls.append(("cleanup", ref.container_name, kwargs.get("remove_volume")))
            return (ContainerRunResult(0),)

    executor = ContainerRepairExecutor(
        tmp_path, ["python", "run_validation.py"], manager=FakeManager())
    baseline = [
        {"sequence": 1, "name": "run_started", "kind": "run", "payload": {"input": "fix"}},
        {"sequence": 2, "name": "run_failed", "kind": "run",
         "payload": {"reason": "before", "error": "failed"}},
    ]
    service = DiagnosisService(tmp_path)
    report = service.validate_repair(
        "run-old", baseline, executor=executor, approval=True)
    assert report["validation_status"] == "verified"
    assert report["fix_validated"] is True
    assert report["candidate_source"] == "executor"
    assert report["candidate_run_id"] == f"container-{report['fix_id']}"
    execution = report["plan"]["diagnosis"]["rerun_plan"]
    assert execution["default_mode"] == "plan_only"
    assert any(call[0] == "exec" for call in calls)
    assert any(call[0] == "cleanup" for call in calls)
    isolated_workspaces = list(
        (tmp_path / ".krelcode" / "time-travel" / "workspaces").glob("repair-*"))
    assert isolated_workspaces and (isolated_workspaces[0] / "app.py").read_text() == "value = 1\n"


def test_container_network_proxy_policy_and_capabilities(monkeypatch, tmp_path) -> None:
    from krelcode.execution.safety.sandbox_environment import (
        container_network_plan,
        sandbox_environment_capabilities,
    )

    monkeypatch.setattr(
        "krelcode.execution.safety.sandbox_runtime.shutil.which",
        lambda name: "/usr/bin/docker" if name == "docker" else None,
    )
    runtime = SandboxRuntimePolicy(SandboxResourceLimits(), allowed_domains=("api.example.com",))
    policy = ContainerSessionPolicy(
        enabled=True, container_name="krelcode-net",
        workspace_volume="krelcode-ws-net", workspace_mount="/workspace",
        image_reference="python:3.12-slim",
        metadata={"network_proxy_url": "http://proxy.local:8080",
                  "network_allowlist": ["api.example.com"]},
    )
    args, env, plan = container_network_plan(policy, network_allowed=True)
    assert args == ["--network", "bridge"]
    assert env["HTTP_PROXY"] == "http://proxy.local:8080"
    assert env["HTTPS_PROXY"] == "http://proxy.local:8080"
    assert plan["mode"] == "proxy" and plan["enforced"] is True
    argv = runtime.container_session_run_argv(
        policy, platform=current_process_platform(), network_allowed=True)
    text = " ".join(argv)
    assert "--env HTTP_PROXY=http://proxy.local:8080" in text
    assert "krelcode.network_mode=proxy" in text

    no_proxy = ContainerSessionPolicy(
        enabled=True, container_name="krelcode-net2",
        workspace_volume="krelcode-ws-net2", workspace_mount="/workspace",
        image_reference="python:3.12-slim",
        metadata={"network_allowlist": ["api.example.com"]},
    )
    with pytest.raises(ValueError, match="egress proxy"):
        runtime.container_session_run_argv(
            no_proxy, platform=current_process_platform(), network_allowed=True)
    none_args, none_env, none_plan = container_network_plan(policy, network_allowed=False)
    assert none_args == ["--network", "none"] and none_env == {}
    assert none_plan["enforced"] is True

    caps = sandbox_environment_capabilities(SimpleNamespace(
        backend="container", process_platform=current_process_platform(),
        network=False, resource_limits=SandboxResourceLimits(),
        container_image="python:3.12-slim", allowed_domains=()))
    assert caps.supports_agent_in_sandbox is True
    assert caps.supports_isolated_workspace is True
    assert caps.supports_filesystem_snapshot is True
    assert caps.domain_egress_control is True
    assert caps.metadata["supports_image_digest"] is True
    assert caps.metadata["supports_artifact_transfer"] is True


def test_container_snapshot_manager_commit_export_restore(tmp_path) -> None:
    from krelcode.execution.safety.sandbox_runtime import ContainerRunResult
    from krelcode.scheduling.runtime.environment.workspace import ContainerSnapshotManager

    calls: list[list[str]] = []
    events: list[dict[str, object]] = []

    def fake_runner(argv, timeout):
        calls.append(list(argv))
        if argv[1] == "commit":
            return ContainerRunResult(0, stdout="sha256:img\n")
        return ContainerRunResult(0)

    manager = ContainerSnapshotManager(
        runner=fake_runner, event_sink=events.append)
    ref = ContainerSessionRef(
        session_id="s-snap", environment_id="env-snap",
        container_name="krelcode-snap", workspace_volume="krelcode-ws-snap",
        workspace_mount="/workspace", image_reference="python:3.12-slim",
        state=ContainerSessionState.RUNNING, metadata={"container_id": "cid-snap"})
    before = len(calls)
    committed = manager.commit(ref, "krelcode-snapshot:latest", message="checkpoint")
    assert committed["schema"] == "container-snapshot-v1"
    assert committed["image_reference"] == "krelcode-snapshot:latest"
    assert committed["image_id"] == "sha256:img"
    assert calls[before][-2:] == ["krelcode-snap", "krelcode-snapshot:latest"]
    assert "commit" in calls[before] and "-m" in calls[before]

    host_dir = tmp_path / "exported"
    exported = manager.export_workspace(ref, host_dir)
    assert exported["kind"] == "workspace_export"
    assert host_dir.is_dir()
    assert calls[-1][1:3] == ["cp", "krelcode-snap:/workspace/."]
    restored = manager.restore_workspace(ref, host_dir)
    assert restored["kind"] == "workspace_restore"
    assert calls[-1][1:3] == ["cp", f"{host_dir.resolve()}/."]
    types = [item["event_type"] for item in events]
    assert types == [
        "container.snapshot_committed",
        "container.workspace_exported",
        "container.workspace_restored",
    ]


def test_container_image_cache_templates_prewarm_and_prune(monkeypatch, tmp_path) -> None:
    from krelcode.execution.safety.sandbox_runtime import ContainerRunResult
    from krelcode.scheduling.runtime.environment.workspace import ContainerImageCacheManager

    monkeypatch.setattr(
        "krelcode.scheduling.runtime.environment.workspace.shutil.which",
        lambda name: "/usr/bin/docker" if name == "docker" else None,
    )
    digest = "sha256:" + "c" * 64
    state = {"pulled": False}
    calls: list[list[str]] = []
    events: list[dict[str, object]] = []

    def fake_runner(argv, timeout):
        calls.append(list(argv))
        if argv[1:3] == ["image", "inspect"]:
            if not state["pulled"]:
                return ContainerRunResult(1, stderr="No such image")
            return ContainerRunResult(0, stdout=f"sha256:img {digest}\n")
        if argv[1:2] == ["pull"]:
            state["pulled"] = True
            return ContainerRunResult(0, stdout="pulled\n")
        if argv[1:3] == ["image", "rm"]:
            return ContainerRunResult(0)
        return ContainerRunResult(0)

    cache = ContainerImageCacheManager(
        tmp_path / "image-cache", runner=fake_runner, event_sink=events.append)
    first = cache.ensure_image(
        "python:3.12-slim", digest=digest, template="code")
    assert first["state"] == "ready"
    assert first["template"] == "code"
    assert first["digest"] == digest
    assert any(call[1:2] == ["pull"] for call in calls)
    pull_count = sum(1 for call in calls if call[1:2] == ["pull"])
    second = cache.ensure_image("python:3.12-slim", digest=digest)
    assert second["state"] == "ready"
    assert sum(1 for call in calls if call[1:2] == ["pull"]) == pull_count
    assert any(item["event_type"] == "container.image_cache_hit" for item in events)
    template = cache.register_template(
        "repo-python", "python:3.12-slim", digest=digest,
        metadata={"dependencies": ["pytest"]})
    assert template["template"] == "repo-python"
    templates = cache.list_templates()
    assert templates["repo-python"]["digest"] == digest
    assert cache.stats()["count"] >= 1
    dry = cache.prune(dry_run=True, keep=["python:3.12-slim@" + digest])
    assert dry["removed"] == []
    pruned = cache.prune(remove_from_engine=True)
    assert len(pruned["removed"]) >= 1
    assert any(call[1:3] == ["image", "rm"] for call in calls)

    missing = ContainerImageCacheManager(
        tmp_path / "image-cache-2", runner=fake_runner)
    state["pulled"] = False
    with pytest.raises(Exception, match="禁止拉取"):
        missing.ensure_image("new:latest", allow_pull=False)
    with pytest.raises(ValueError, match="sha256"):
        missing.ensure_image("new:latest", digest="bad")


def test_container_runtime_metrics_collector() -> None:
    from krelcode.execution.safety.sandbox_environment import (
        ContainerRuntimeMetrics,
        build_container_runtime_metrics,
    )

    events = [
        {"event_type": "container.started", "container_name": "c1", "timestamp": 10.0},
        {"event_type": "container.exec", "container_name": "c1", "exit_code": 0, "duration_ms": 100, "timestamp": 11.0},
        {"event_type": "container.exec", "container_name": "c1", "exit_code": 2, "duration_ms": 300, "timestamp": 12.0},
        {"event_type": "container.artifact_exported", "container_name": "c1", "timestamp": 13.0},
        {"event_type": "container.image_pulled", "image_reference": "img", "timestamp": 14.0},
        {"event_type": "container.image_cache_hit", "image_reference": "img", "timestamp": 15.0},
        {"event_type": "container.cleaned_up", "container_name": "c1", "timestamp": 16.0},
    ]
    metrics = build_container_runtime_metrics(events)
    assert metrics["schema"] == "container-runtime-metrics-v1"
    assert metrics["containers_started"] == 1
    assert metrics["containers_active"] == 0
    assert metrics["exec_count"] == 2
    assert metrics["exec_failures"] == 1
    assert metrics["exec_duration_ms_total"] == 400.0
    assert metrics["exec_duration_ms_avg"] == 200.0
    assert metrics["artifact_exports"] == 1
    assert metrics["image_pulls"] == 1
    assert metrics["image_cache_hits"] == 1
    assert metrics["by_container"]["c1"] == 5

    collector = ContainerRuntimeMetrics()
    for item in events:
        collector.record(item)
    assert collector.snapshot() == metrics


def test_container_gc_manager_unifies_image_and_session_gc() -> None:
    from krelcode.scheduling.runtime.environment.templates import ContainerGCManager

    pruned: dict[str, object] = {}
    events: list[dict[str, object]] = []

    class FakeImages:
        def stats(self):
            return {"entries": [
                {"image_spec": "a:1", "last_used_at": 10},
                {"image_spec": "b:1", "last_used_at": 30},
                {"image_spec": "c:1", "last_used_at": 20},
            ]}
        def prune(self, **kwargs):
            pruned.update(kwargs)
            return {"removed": ["a:1", "c:1"], "failed": [], "dry_run": kwargs.get("dry_run", False)}

    class FakeSessions:
        def __init__(self):
            self.calls: list[dict[str, object]] = []
        def sweep_orphans(self, refs, **kwargs):
            self.calls.append({"refs": list(refs), **kwargs})
            return ("s-old",)

    sessions = FakeSessions()
    manager = ContainerGCManager(FakeImages(), sessions, event_sink=events.append)
    report = manager.run(
        refs=["ref-1"], max_images=1, remove_from_engine=True,
        active_session_ids=["active"], remove_volumes=True)
    assert report["schema"] == "container-gc-v1"
    assert pruned["keep"] == ["b:1"]
    assert pruned["remove_from_engine"] is True
    assert sessions.calls[0]["remove_volumes"] is True
    assert report["swept_sessions"] == ["s-old"]
    assert events[0]["event_type"] == "container.gc_completed"
    assert events[0]["removed_images"] == 2

    dry = manager.run(refs=[], dry_run=True)
    assert dry["dry_run"] is True
    assert len(sessions.calls) == 1


def test_remote_microvm_snapshot_restore_extension() -> None:
    from krelcode.contracts.environment import EnvironmentCreateRequest
    from krelcode.contracts.environment_models import EnvironmentWorkspacePolicy
    from krelcode.contracts.isolation import RemoteMicroVMInstance
    from krelcode.scheduling.runtime.environment.microvm import RemoteMicroVMEnvironmentProvisioner

    class Remote:
        def __init__(self, *, supports_snapshot: bool = True):
            self.supports_snapshot = supports_snapshot
            self.snapshot_payload: dict[str, object] = {}
        async def create(self, **kwargs):
            return RemoteMicroVMInstance(
                instance_id="microvm-1", workspace_root="/remote/old",
                backend="firecracker")
        async def terminate(self, instance_id: str) -> bool:
            return instance_id == "microvm-1"
        async def snapshot(self, instance_id: str, *, purpose="", metadata=None):
            self.snapshot_payload = {
                "snapshot_id": "snap-1", "workspace_digest": "ws-digest",
                "image_digest": "sha256:img", "path": "/remote/snap-1",
                "size_bytes": 1024, "object_count": 3,
            }
            return self.snapshot_payload
        async def restore(self, instance_id: str, snapshot):
            return RemoteMicroVMInstance(
                instance_id=instance_id, workspace_root="/remote/restored",
                backend="firecracker", metadata={"restored": True})

    async def scenario():
        remote = Remote()
        provisioner = RemoteMicroVMEnvironmentProvisioner(remote)
        assert provisioner.capabilities().supports_snapshots is True
        contract = EnvironmentContract(
            environment_id="microvm", kind=EnvironmentKind.MANAGED,
            workspace=EnvironmentWorkspacePolicy(enabled=True))
        instance = await provisioner.create(EnvironmentCreateRequest(
            contract=contract, task_id="task-1"))
        snapshot = await provisioner.snapshot(instance.instance_id, purpose="repair")
        assert snapshot.snapshot_id == "snap-1"
        assert snapshot.workspace_digest == "ws-digest"
        assert snapshot.image_digest == "sha256:img"
        assert snapshot.object_count == 3
        restored = await provisioner.restore(instance.instance_id, snapshot)
        assert restored.workspace_root == "/remote/restored"
        assert restored.metadata["restored_snapshot_id"] == "snap-1"

        class NoSnapRemote:
            async def create(self, **kwargs):
                return RemoteMicroVMInstance(
                    instance_id="microvm-2", workspace_root="/remote/old",
                    backend="firecracker")
            async def terminate(self, instance_id: str) -> bool:
                return instance_id == "microvm-2"
        provisioner2 = RemoteMicroVMEnvironmentProvisioner(NoSnapRemote())
        assert provisioner2.capabilities().supports_snapshots is False
        instance2 = await provisioner2.create(EnvironmentCreateRequest(
            contract=contract, task_id="task-2"))
        with pytest.raises(RuntimeError, match="不支持 Snapshot"):
            await provisioner2.snapshot(instance2.instance_id)

    asyncio.run(scenario())
