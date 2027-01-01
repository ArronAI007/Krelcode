"""Time travel debugger: recorded timeline, deterministic replay and fork plans."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import urllib.request
from pathlib import Path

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
