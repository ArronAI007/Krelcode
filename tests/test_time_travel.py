"""Time travel debugger: recorded timeline, deterministic replay and fork plans."""

from __future__ import annotations

import asyncio
import json
import shutil
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from krelcode.core.events import (
    LLMResponseReceived,
    RunFinished,
    RunStarted,
    StepStarted,
    ToolCallCompleted,
    ToolCallStarted,
)
from krelcode.core.messages import Message, ToolCall
from krelcode.core.events import EventBus
from krelcode.interfaces.webui.server import DashboardHTTPServer
from krelcode.interfaces.webui.store import DashboardStore
from krelcode.observability.models import RunManifest
from krelcode.state.session.commands.builtin import builtin_command_registry
from krelcode.state.session.restore import (
    build_time_travel_report,
    replay_time_travel,
)
from krelcode.state.session.rewind import create_time_travel_fork_plan
from krelcode.state.session.session_files import TimeTravelRecorder
from krelcode.state.session.controller import WorkspaceCheckpointRecorder
from krelcode.state.session.lifecycle import WorkspaceSnapshotStore
from krelcode.state.storage.state_store import ShadowGitStore

TOKEN = "TEST-TOKEN-TIME-TRAVEL"


def _emit(bus: EventBus, event: object) -> None:
    asyncio.run(bus.emit(event))  # type: ignore[arg-type]


def _record_session(
    tmp_path: Path,
    session_id: str = "session-tt",
) -> list[Message]:
    history: list[Message] = [Message.system("system")]
    bus = EventBus()
    recorder = TimeTravelRecorder(
        tmp_path,
        lambda: history,
        session_id=session_id,
    )
    recorder.attach(bus)
    _emit(bus, RunStarted(
        user_input="fix the bug", session_id=session_id, turn_id="turn-1",
        observed_at=100.0))
    history.append(Message.user("fix the bug"))
    _emit(bus, StepStarted(step=1, observed_at=101.0))
    assistant = Message.assistant(
        "reading file",
        tool_calls=[ToolCall(id="call-read", name="read_file",
                             arguments={"path": "a.py"})],
    )
    _emit(bus, LLMResponseReceived(
        assistant,
        usage={"input_tokens": 10, "output_tokens": 4},
        call_id="model-call-1", attempt_id="attempt-1",
        session_id=session_id, turn_id="turn-1", step=1,
        provider="mock", model="mock-model",
        request_messages=(Message.user("fix the bug"),),
        observed_at=102.0,
    ))
    history.append(assistant)
    _emit(bus, ToolCallStarted(
        ToolCall(id="call-read", name="read_file", arguments={"path": "a.py"}),
        observed_at=103.0,
    ))
    _emit(bus, ToolCallCompleted(
        ToolCall(id="call-read", name="read_file", arguments={"path": "a.py"}),
        "file content", False,
        execution={"status": "success", "side_effect_observed": False},
        observed_at=104.0,
    ))
    history.append(Message.tool_result(
        "call-read", "file content", tool_name="read_file", is_error=False))
    # A second step mutates a file with a recorded side effect.
    _emit(bus, StepStarted(step=2, observed_at=105.0))
    assistant2 = Message.assistant(
        "writing file",
        tool_calls=[ToolCall(id="call-write", name="write_file",
                             arguments={"path": "a.py", "content": "x"})],
    )
    _emit(bus, LLMResponseReceived(
        assistant2,
        usage={"input_tokens": 20, "output_tokens": 5},
        call_id="model-call-2", attempt_id="attempt-2",
        session_id=session_id, turn_id="turn-1", step=2,
        provider="mock", model="mock-model",
        request_messages=tuple(history),
        observed_at=106.0,
    ))
    history.append(assistant2)
    _emit(bus, ToolCallStarted(
        ToolCall(id="call-write", name="write_file",
                 arguments={"path": "a.py", "content": "x"}),
        observed_at=107.0,
    ))
    _emit(bus, ToolCallCompleted(
        ToolCall(id="call-write", name="write_file",
                 arguments={"path": "a.py", "content": "x"}),
        "written", False,
        execution={"status": "success", "side_effect_observed": True,
                   "action_id": "act-write", "evidence_digest": "ev-write"},
        observed_at=108.0,
    ))
    history.append(Message.tool_result(
        "call-write", "written", tool_name="write_file", is_error=False))
    _emit(bus, RunFinished(final_text="done", turn_id="turn-1", observed_at=109.0))
    recorder.detach()
    return history


def test_recorder_builds_step_timeline_and_state(tmp_path: Path) -> None:
    _record_session(tmp_path)
    report = build_time_travel_report(tmp_path, session_id="session-tt")
    assert report["source"] == "time_travel_recorder"
    assert report["schema"] == "time-travel-v1"
    timeline = report["timeline"]
    assert [item["type"] for item in timeline] == [
        "run_started", "step_started", "llm_response", "tool_call",
        "tool_result", "step_started", "llm_response", "tool_call",
        "tool_result", "run_finished",
    ]
    assert [item["kind"] for item in timeline[:4]] == [
        "lifecycle", "lifecycle", "model", "tool"]
    final_state = report["state"]
    assert final_state["run_status"] == "succeeded"
    assert final_state["history_size"] == 6
    assert final_state["history_tail"][-1]["role"] == "tool"
    assert len(final_state["completed_tools"]) == 2
    assert "a.py" in final_state["files_touched"]
    assert final_state["model_outputs"][0]["output_digest"]
    assert "checkpoints" in final_state
    assert report["replay"]["deterministic"] is True
    assert report["replay"]["mismatches"] == []


def test_replay_verifies_recorded_facts_and_classifies_side_effects(
    tmp_path: Path,
) -> None:
    _record_session(tmp_path)
    replay = replay_time_travel(tmp_path, session_id="session-tt")
    assert replay["deterministic"] is True
    assert replay["verified"] is True
    assert replay["replay_policy"]["mode"] == "recorded_facts_only"
    assert replay["replay_policy"]["no_tool_side_effects_executed"] is True
    effects = {item["tool_name"]: item for item in replay["side_effects"]}
    assert effects["read_file"]["action"] == "replay_recorded"
    assert effects["write_file"]["action"] == "reconcile"
    assert effects["write_file"]["reconciliation"]["requires_authoritative_query"] is True
    assert replay["steps"][0]["action"] == "replay_recorded"

    # Tamper with a recorded history digest: replay must report the mismatch.
    path = tmp_path / ".krelcode" / "time-travel" / "session-tt.jsonl"
    lines = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    for record in lines:
        if record.get("type") == "step_started":
            record["history_digest"] = "0" * 64
            break
    path.write_text("\n".join(json.dumps(item) for item in lines) + "\n")
    tampered = replay_time_travel(tmp_path, session_id="session-tt")
    assert tampered["deterministic"] is False
    assert tampered["mismatches"]


def test_fork_plan_mutates_input_and_reconciles_later_side_effects(
    tmp_path: Path,
) -> None:
    _record_session(tmp_path)
    report = build_time_travel_report(tmp_path, session_id="session-tt")
    model_entry = next(
        item for item in report["timeline"] if item["type"] == "llm_response")
    plan = create_time_travel_fork_plan(
        tmp_path, session_id="session-tt",
        sequence=model_entry["sequence"], edit="read docs instead",
    )
    assert plan["schema"] == "time-travel-fork-v1"
    assert plan["mutation"]["type"] == "replace_step_input"
    assert plan["instruction"] == "read docs instead"
    # The edited user message replaces the previous user turn in base history.
    last_user = [m for m in plan["base_history"] if m.get("role") == "user"][-1]
    assert last_user["content"] == "read docs instead"
    actions = {step["tool_name"]: step["action"]
               for step in plan["replay_plan"] if step["kind"] == "tool"}
    assert actions["read_file"] == "replay_recorded"
    assert actions["write_file"] == "reconcile"
    assert plan["safety"]["safe_to_autorun"] is False
    assert plan["safety"]["requires_confirmation"] is True
    artifact = Path(plan["artifact_path"])
    assert artifact.is_file()
    assert artifact.parent == tmp_path / ".krelcode" / "time-travel" / "forks"

    # Editing tool arguments marks the tool call for replay with mutated args.
    tool_entry = next(
        item for item in report["timeline"] if item["type"] == "tool_call")
    tool_plan = create_time_travel_fork_plan(
        tmp_path, session_id="session-tt",
        sequence=tool_entry["sequence"],
        edit=json.dumps({"path": "b.py"}),
    )
    assert tool_plan["mutation"]["type"] == "replace_tool_arguments"
    write_step = next(
        step for step in tool_plan["replay_plan"]
        if step.get("tool_call_id") == "call-read")
    assert write_step["action"] == "rerun_tool"
    assert write_step["mutated_arguments"] == {"path": "b.py"}


def _write_manifest(workspace: Path, session_id: str) -> None:
    run_dir = workspace / ".krelcode" / "observability" / "runs" / "run-tt"
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = RunManifest(
        run_id="run-tt", started_at=time.time(), workspace_root=str(workspace),
        code_version="test", provider="mock", model="mock",
        run_mode="test", permission_mode="default", config_hash="c",
        tool_catalog_hash="t", session_id=session_id,
    )
    (run_dir / "manifest.json").write_text(
        json.dumps(manifest.to_dict()), encoding="utf-8")


def test_time_travel_http_api_and_registered_command(tmp_path: Path) -> None:
    _record_session(tmp_path)
    _write_manifest(tmp_path, "session-tt")
    store = DashboardStore(tmp_path)
    instance = DashboardHTTPServer(("127.0.0.1", 0), store, TOKEN)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        request = urllib.request.Request(
            f"{base}/api/v1/runs/run-tt/time-travel?token={TOKEN}")
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
        assert response.status == 200
        assert body["session_id"] == "session-tt"
        assert len(body["timeline"]) == 10
        sequence = body["timeline"][2]["sequence"]

        replay_request = urllib.request.Request(
            f"{base}/api/v1/runs/run-tt/time-travel/replay?token={TOKEN}",
            data=json.dumps({"sequence": sequence}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(replay_request, timeout=5) as response:
            replay = json.loads(response.read().decode("utf-8"))
        assert replay["deterministic"] is True

        fork_request = urllib.request.Request(
            f"{base}/api/v1/runs/run-tt/time-travel/fork?token={TOKEN}",
            data=json.dumps({
                "sequence": sequence, "edit": "new instruction",
                "instruction": "new instruction",
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(fork_request, timeout=5) as response:
            fork = json.loads(response.read().decode("utf-8"))
        assert fork["schema"] == "time-travel-fork-v1"
        assert fork["instruction"] == "new instruction"
    finally:
        instance.shutdown()
        thread.join(timeout=5)

    assert builtin_command_registry().resolve("timeline") is not None


def test_cli_timeline_fork_returns_rerun_prompt(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from krelcode.state.session.commands.handlers.session_ops import handle_timeline

    _record_session(tmp_path)
    report = build_time_travel_report(tmp_path, session_id="session-tt")
    target = next(
        item for item in report["timeline"] if item["type"] == "llm_response")
    forked: dict[str, object] = {}

    class Lifecycle:
        session_path = tmp_path / ".krelcode" / "sessions" / "session-tt.jsonl"

        def fork(self, title: str, *, history: object = None):
            forked["title"] = title
            forked["history"] = list(history or [])
            return tmp_path / ".krelcode" / "sessions" / "new.jsonl"

    ctx = SimpleNamespace(
        session_lifecycle=Lifecycle(),
        session_path=None,
        workspace_root=tmp_path,
        request=SimpleNamespace(arguments=(
            f"fork {target['index']} --edit 'read docs instead' --force")),
    )
    result = asyncio.run(handle_timeline(ctx))  # type: ignore[arg-type]
    assert result.handled is True
    assert result.run_prompt == "read docs instead"
    assert forked["history"]
    assert any("已从检查点创建并切换" in line for line in result.output)


def test_workspace_snapshot_preview_conflict_safe_restore(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("v1\n", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.py").write_text("b1\n", encoding="utf-8")
    store = WorkspaceSnapshotStore(tmp_path)
    snap = store.snapshot(
        session_id="session-ws", turn_id="turn-1", step=1,
        event="tool_call_started", phase="pre_tool")
    snapshot_id = str(snap["snapshot_id"])
    assert snap["stats"]["file_count"] == 2  # type: ignore[index]

    (tmp_path / "a.txt").write_text("v2\n", encoding="utf-8")
    (tmp_path / "sub" / "b.py").unlink()
    (tmp_path / "new.txt").write_text("created later\n", encoding="utf-8")
    preview = store.preview_restore(snapshot_id)
    assert preview["conflicts"] == ["a.txt"]
    assert preview["missing_files"] == ["sub/b.py"]
    assert preview["extras"] == ["new.txt"]
    assert preview["requires_confirmation"] is True
    assert "+v1" in preview["diffs"]["a.txt"]["preview"]
    assert "-v2" in preview["diffs"]["a.txt"]["preview"]

    aborted = store.restore(snapshot_id, mode="abort", session_id="session-ws")
    assert aborted["status"] == "aborted"
    assert (tmp_path / "a.txt").read_text() == "v2\n"
    assert not (tmp_path / "sub" / "b.py").exists()

    kept = store.restore(snapshot_id, mode="keep_current", session_id="session-ws")
    assert kept["status"] == "applied"
    assert kept["skipped_conflicts"] == ["a.txt"]
    assert (tmp_path / "a.txt").read_text() == "v2\n"
    assert (tmp_path / "sub" / "b.py").read_text() == "b1\n"
    assert (tmp_path / "new.txt").exists()

    needs_force = store.restore(snapshot_id, mode="apply")
    assert needs_force["status"] == "conflict_requires_force"
    applied = store.restore(
        snapshot_id, mode="apply", force=True, delete_extra=True,
        session_id="session-ws")
    assert applied["status"] == "applied"
    assert (tmp_path / "a.txt").read_text() == "v1\n"
    assert (tmp_path / "sub" / "b.py").read_text() == "b1\n"
    assert not (tmp_path / "new.txt").exists()
    assert applied["safety_snapshot_id"]
    safety = store.load(str(applied["safety_snapshot_id"]))
    assert "new.txt" in safety["files"]


def test_workspace_recorder_captures_command_file_changes(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("before\n", encoding="utf-8")
    bus = EventBus()
    recorder = WorkspaceCheckpointRecorder(tmp_path, lambda: "session-ws2")
    recorder.attach(bus)
    _emit(bus, RunStarted(
        user_input="run command", session_id="session-ws2",
        turn_id="turn-1", observed_at=10.0))
    _emit(bus, StepStarted(step=1, observed_at=11.0))
    call = ToolCall(id="cmd-1", name="run_command", arguments={"command": "fmt"})
    _emit(bus, ToolCallStarted(call, observed_at=12.0))
    (tmp_path / "app.py").write_text("after\n", encoding="utf-8")
    _emit(bus, ToolCallCompleted(
        call, "ok", False,
        execution={"status": "success", "side_effect_observed": True},
        observed_at=13.0))
    _emit(bus, RunFinished(final_text="done", turn_id="turn-1", observed_at=14.0))
    recorder.detach()
    snapshots = recorder.store.list_snapshots(session_id="session-ws2")
    phases = [(item["event"], item["phase"]) for item in snapshots]
    assert ("tool_call_started", "pre_tool") in phases
    assert ("tool_call_completed", "post_tool") in phases
    pre = next(item for item in snapshots if item["phase"] == "pre_tool")
    post = next(item for item in snapshots if item["phase"] == "post_tool")
    assert pre["files"]["app.py"]["digest"] != post["files"]["app.py"]["digest"]
    info = recorder.store.timeline_info("session-ws2", 13.0)
    assert info["snapshot_id"] == post["snapshot_id"]
    assert "app.py" in info["changed_files"]


def test_fork_plan_materializes_isolated_workspace(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("print('base')\n", encoding="utf-8")
    ws_store = WorkspaceSnapshotStore(tmp_path)
    ws_store.snapshot(
        session_id="session-tt", turn_id="turn-1", step=1,
        event="baseline", phase="baseline", created_at=99.0)
    _record_session(tmp_path)
    report = build_time_travel_report(tmp_path, session_id="session-tt")
    model_entry = next(
        item for item in report["timeline"] if item["type"] == "llm_response")
    checkpoint_report = build_time_travel_report(
        tmp_path, session_id="session-tt", sequence=model_entry["sequence"])
    workspace_state = checkpoint_report["state"]["checkpoints"]["workspace"]
    assert workspace_state["snapshot_id"]
    assert "a.py" in workspace_state["changed_files"]
    plan = create_time_travel_fork_plan(
        tmp_path, session_id="session-tt",
        sequence=model_entry["sequence"], edit="change it",
    )
    isolated = plan["isolated_workspace"]
    assert isolated["snapshot_id"]
    target = Path(str(isolated["target"]))
    assert target.is_dir()
    assert (target / "a.py").read_text() == "print('base')\n"
    assert isolated["file_count"] >= 1


def test_shadow_git_sync_and_memory_index_without_touching_user_git(
    tmp_path: Path,
) -> None:
    if not shutil.which("git"):
        pytest.skip("git is not installed")
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    store = WorkspaceSnapshotStore(tmp_path)
    first = store.snapshot(
        session_id="session-git", turn_id="turn-1", step=1,
        event="step_started", phase="baseline", created_at=20.0)
    (tmp_path / "a.txt").write_text("two\n", encoding="utf-8")
    second = store.snapshot(
        session_id="session-git", turn_id="turn-1", step=2,
        event="run_finished", phase="final", created_at=21.0)
    shadow = ShadowGitStore(tmp_path)
    synced = shadow.sync_snapshot(first)
    assert synced["commit"]
    assert synced["ref"].startswith("refs/krelcode/checkpoints/")
    assert not (tmp_path / ".git").exists()
    assert (tmp_path / ".krelcode" / "time-travel" / "shadow.git" / "HEAD").is_file()
    shadow.sync_snapshot(second)
    index = shadow.memory_index(session_id="session-git", limit=10)
    assert index["source"] == "shadow_git"
    assert index["count"] == 2
    commits = index["commits"]
    assert {item["checkpoint_id"] for item in commits} == {
        first["snapshot_id"], second["snapshot_id"]}
    assert all("a.txt" in item["changed_files"] for item in commits)
    assert any(item["event"] == "run_finished" for item in commits)


def test_time_travel_workspace_http_preview_and_restore(tmp_path: Path) -> None:
    _record_session(tmp_path)
    _write_manifest(tmp_path, "session-tt")
    (tmp_path / "code.txt").write_text("base\n", encoding="utf-8")
    ws_store = WorkspaceSnapshotStore(tmp_path)
    snap = ws_store.snapshot(
        session_id="session-tt", event="baseline", phase="baseline",
        created_at=100.0)
    snapshot_id = str(snap["snapshot_id"])
    (tmp_path / "code.txt").write_text("changed\n", encoding="utf-8")
    store = DashboardStore(tmp_path)
    instance = DashboardHTTPServer(("127.0.0.1", 0), store, TOKEN)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        request = urllib.request.Request(
            f"{base}/api/v1/runs/run-tt/time-travel?workspace_snapshot={snapshot_id}&token={TOKEN}")
        with urllib.request.urlopen(request, timeout=5) as response:
            preview = json.loads(response.read().decode("utf-8"))
        assert preview["conflicts"] == ["code.txt"]
        assert preview["requires_confirmation"] is True

        restore_request = urllib.request.Request(
            f"{base}/api/v1/runs/run-tt/time-travel/workspace-restore?token={TOKEN}",
            data=json.dumps({
                "snapshot_id": snapshot_id, "mode": "apply", "force": True,
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(restore_request, timeout=5) as response:
            result = json.loads(response.read().decode("utf-8"))
        assert result["status"] == "applied"
        assert (tmp_path / "code.txt").read_text() == "base\n"
    finally:
        instance.shutdown()
        thread.join(timeout=5)


def test_workspace_three_way_merge_uses_parent_snapshot(tmp_path: Path) -> None:
    if not shutil.which("git"):
        pytest.skip("git is not installed")
    path = tmp_path / "merge.txt"
    path.write_text("a\nb\nc\nd\ne\n", encoding="utf-8")
    store = WorkspaceSnapshotStore(tmp_path)
    base = store.snapshot(
        session_id="s-merge", event="baseline", phase="pre_tool",
        created_at=10.0, force=True)
    path.write_text("a\nB\nc\nd\ne\n", encoding="utf-8")
    target = store.snapshot(
        session_id="s-merge", event="post_tool", phase="post_tool",
        created_at=11.0, force=True)
    assert target["parent_snapshot_id"] == base["snapshot_id"]
    path.write_text("a\nb\nc\nd\nE\n", encoding="utf-8")
    result = store.restore(
        str(target["snapshot_id"]), mode="merge", force=True,
        session_id="s-merge")
    assert result["status"] == "applied"
    assert "merge.txt" in result["merged"]
    assert path.read_text(encoding="utf-8") == "a\nB\nc\nd\nE\n"


def test_cli_timeline_workspace_and_shadow_git(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from krelcode.state.session.commands.handlers.session_ops import handle_timeline

    (tmp_path / "code.txt").write_text("base\n", encoding="utf-8")
    ws_store = WorkspaceSnapshotStore(tmp_path)
    snap = ws_store.snapshot(
        session_id="session-cli", event="baseline", phase="baseline",
        created_at=10.0, force=True)
    snapshot_id = str(snap["snapshot_id"])
    (tmp_path / "code.txt").write_text("changed\n", encoding="utf-8")

    class Lifecycle:
        session_path = tmp_path / ".krelcode" / "sessions" / "session-cli.jsonl"

    def call(arguments: str):
        ctx = SimpleNamespace(
            session_lifecycle=Lifecycle(), session_path=None,
            workspace_root=tmp_path,
            request=SimpleNamespace(arguments=arguments),
        )
        return asyncio.run(handle_timeline(ctx))  # type: ignore[arg-type]

    preview = call(f"workspace preview {snapshot_id}")
    assert preview.handled is True
    assert any("conflicts=1" in line for line in preview.output)
    restored = call(f"workspace restore {snapshot_id} --mode apply --force")
    assert any("status=applied" in line for line in restored.output)
    assert (tmp_path / "code.txt").read_text() == "base\n"
    if not shutil.which("git"):
        return
    synced = call("git sync")
    assert any("synced" in line for line in synced.output)
    log = call("git log")
    assert any("shadow git memory index" in line for line in log.output)
