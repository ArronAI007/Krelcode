"""Trace-to-test replay harness: scrubbing, mocks, assertions and regression gate."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from krelcode.scheduling.benchmarks import cli_dispatch, replay_cli, replay_harness as rh


def _event(seq: int, name: str, kind: str, payload: dict[str, object] | None = None) -> dict[str, object]:
    return {
        "run_id": "run-replay", "sequence": seq, "timestamp": 10.0 + seq,
        "event_id": f"e-{seq}", "trace_id": "t" * 32, "session_id": "s-replay",
        "turn_id": "turn-1", "kind": kind, "name": name, "span_id": f"s{seq}",
        "parent_span_id": "", "payload": payload or {},
    }


def _trace_events(*, secret: str = "sk-replay-super-secret", side_effect: str = "none") -> list[dict[str, object]]:
    return [
        _event(1, "run_started", "run", {"task_id": "t1", "input": "fix bug"}),
        _event(2, "model_request", "model", {"model": "m", "provider": "p"}),
        _event(3, "tool_call_started", "tool", {"tool_call": {
            "id": "call-1", "name": "read_file",
            "arguments": {"path": "src/app.py", "api_key": secret},
        }}),
        _event(4, "tool_call_completed", "tool", {
            "tool_call_id": "call-1", "tool_name": "read_file",
            "content": f"api_key={secret} " + "x" * 400,
            "is_error": False, "side_effect_status": side_effect,
        }),
        _event(5, "run_finished", "run", {"status": "ok"}),
    ]


def test_fixture_scrubs_trims_and_derives_strict_mocks() -> None:
    fixture = rh.build_replay_fixture(
        _trace_events(), fixture_id="fixture-1", task="fix bug",
        assertions={"expected_tool_sequence": ["read_file"], "max_tool_calls": 1,
                    "final_output_schema": {"type": "object", "required": ["ok"],
                                            "properties": {"ok": {"type": "boolean"}}}},
        final_output={"ok": True}, metrics={"total_tokens": 120, "steps": 2})
    assert fixture["schema"] == "replay-fixture-v1"
    assert fixture["fixture_id"] == "fixture-1"
    assert fixture["source_trace_id"] == "t" * 32
    assert fixture["provenance"]["derived"] is True
    assert fixture["provenance"]["lossy"] is True
    assert fixture["provenance"]["authoritative"] is False
    assert fixture["redaction_report"]["leak_scan"] == "passed"
    assert fixture["redaction_report"]["redacted_fields"] >= 1
    assert fixture["truncation_report"]["max_text_chars"] == 200
    assert len(fixture["actions"]) == 1
    action = fixture["actions"][0]
    assert action["tool_name"] == "read_file"
    assert "api_key" not in action["arguments"]
    assert action["arguments"]["path"] == "src/app.py"
    assert len(fixture["tool_mocks"]) == 1
    mock = fixture["tool_mocks"][0]
    assert mock["tool_name"] == "read_file"
    assert mock["args_digest"] == action["arguments_digest"]
    assert mock["side_effect_status"] == "none"
    serialized = json.dumps(fixture, ensure_ascii=False)
    assert "sk-replay-super-secret" not in serialized
    rh.validate_replay_fixture(fixture)

    harness = rh.ReplayHarness()
    report = harness.replay(fixture)
    assert report["schema"] == "replay-report-v1"
    assert report["passed"] is True
    assert report["verdict"] == "pass"
    assert report["mocked"] is True
    assert report["external_system_called"] is False
    assert report["hard_assertions_authoritative"] is True
    assert report["semantic_authoritative"] is False
    assert report["external_system_called"] is False
    observation = report["observations"][0]
    assert observation["mocked"] is True
    assert observation["external_system_called"] is False
    assert observation["status"] == "success"
    assert "sk-replay-super-secret" not in observation["content"]
    assert all(check["passed"] for check in report["checks"])
    check_ids = {check["id"] for check in report["checks"]}
    assert {"tool_sequence", "max_tool_calls", "final_output_schema", "forbid_secret_leak"} <= check_ids


def test_unsafe_side_effect_trace_blocks_by_default() -> None:
    events = _trace_events(side_effect="unknown")
    with pytest.raises(rh.ReplayUnsafeError) as blocked:
        rh.build_replay_fixture(events, fixture_id="unsafe")
    assert blocked.value.code == "replay_unsafe"
    fixture = rh.build_replay_fixture(events, fixture_id="unsafe-allowed", allow_unsafe_replay=True)
    assert fixture["replay_safety"]["replay_safe"] is False
    assert fixture["allow_unsafe_replay"] is True
    # Harness refuses unsafe fixtures unless the fixture was explicitly approved.
    fixture["allow_unsafe_replay"] = False
    body = {key: value for key, value in fixture.items() if key != "fixture_digest"}
    fixture["fixture_digest"] = rh._digest(body)
    report = rh.ReplayHarness().replay(fixture)
    assert report["passed"] is False and report["verdict"] == "blocked"
    assert report["error"] == "replay_unsafe"
    assert report["observations"] == []


def test_strict_tool_mocks_unexpected_calls_and_faults() -> None:
    mocks = [
        rh.ToolMockSpec(tool_name="grep", occurrence=1, content="match", args_digest=rh.arguments_digest({"q": "x"})),
        rh.ToolMockSpec(tool_name="grep", occurrence=2, fault="timeout_before_execution"),
        rh.ToolMockSpec(tool_name="run_command", occurrence=1, fault="tool_error", content="boom", is_error=True),
    ]
    registry = rh.ReplayToolRegistry(mocks)
    first = registry.dispatch("grep", {"q": "x"})
    assert first["mocked"] is True and first["status"] == "success" and first["content"] == "match"
    timeout = registry.dispatch("grep", {"q": "y"})
    assert timeout["status"] == "timeout_before_execution" and timeout["is_error"] is True
    error = registry.dispatch("run_command", {"command": "pytest"})
    assert error["status"] == "error" and error["content"] == "boom"
    with pytest.raises(rh.ReplayToolCallError) as unknown:
        registry.dispatch("write_file", {"path": "a"})
    assert unknown.value.code == "unexpected_tool_call"
    # Different arguments are rejected when a digest is pinned.
    registry2 = rh.ReplayToolRegistry([mocks[0]])
    with pytest.raises(rh.ReplayToolCallError):
        registry2.dispatch("grep", {"q": "other"})

    fixture = rh.build_replay_fixture(
        _trace_events(), fixture_id="strict",
        tool_mocks=[rh.ToolMockSpec(tool_name="read_file", args_digest=rh.arguments_digest({"path": "src/app.py"}),
                                    content="ok")])
    # run_command is not declared -> strict failure, no external call.
    bad = rh.ReplayHarness().replay(fixture, actions=[{"tool_name": "run_command", "arguments": {"command": "ls"}}])
    assert bad["passed"] is False
    assert bad["error"].startswith("unexpected_tool_call")
    assert bad["observations"][0]["mocked"] is False
    assert bad["external_system_called"] is False
    assert any(check["id"] == "tool_mock_strict" and not check["passed"] for check in bad["checks"])


def test_hard_assertions_and_semantic_judge_are_separated() -> None:
    fixture = rh.build_replay_fixture(
        _trace_events(), fixture_id="assertions",
        assertions={
            "expected_tool_sequence": ["read_file"], "required_tools": ["read_file"],
            "forbidden_tools": ["run_command"], "max_tool_calls": 1,
            "max_tokens": 100, "max_cost": 1.0, "max_steps": 3, "max_retries": 0,
            "final_output_schema": {"type": "object", "required": ["ok", "items"],
                                    "properties": {"ok": {"type": "boolean"},
                                                   "items": {"type": "array", "items": {"type": "string"}}}},
            "forbid_side_effects": True, "semantic_rubric": {"min_score": 0.7, "criteria": ["fixes bug"]},
        },
        final_output={"ok": True, "items": ["a"]}, metrics={"total_tokens": 10, "cost": 0.01, "steps": 1, "retries": 0})

    class Judge:
        name = "fake-semantic-judge"
        def score(self, packet):
            assert packet["schema"] == "replay-semantic-judge-packet-v1"
            return {"score": 0.1, "passed": False, "rationale": "weak explanation"}

    report = rh.ReplayHarness(semantic_judge=Judge()).replay(fixture)
    assert report["passed"] is True
    assert report["semantic"]["score"] == 0.1
    assert report["semantic"]["authoritative"] is False
    assert report["semantic"]["blocking"] is False
    assert report["hard_assertions_authoritative"] is True

    # Hard failures cannot be overridden by a high semantic score.
    class GenerousJudge:
        name = "generous"
        def score(self, packet):
            return {"score": 1.0, "passed": True, "rationale": "looks fine"}

    failed = rh.ReplayHarness(semantic_judge=GenerousJudge()).replay(
        fixture, final_output={"ok": "wrong"}, metrics={"total_tokens": 999, "cost": 2.0, "steps": 9, "retries": 2})
    assert failed["passed"] is False
    failed_ids = {check["id"] for check in failed["checks"] if not check["passed"]}
    assert {"final_output_schema", "max_tokens", "max_cost", "max_steps", "max_retries"} <= failed_ids
    assert failed["semantic"]["score"] == 1.0

    # Semantic provider errors are visible but non-blocking.
    class BrokenJudge:
        name = "broken"
        def score(self, packet):
            raise RuntimeError("judge unavailable")

    broken = rh.ReplayHarness(semantic_judge=BrokenJudge()).replay(fixture)
    assert broken["passed"] is True
    assert broken["semantic"]["error"].startswith("RuntimeError")
    assert broken["semantic"]["authoritative"] is False

    # Missing metric fails closed when an explicit limit is configured.
    missing = rh.ReplayHarness().replay(fixture, metrics={"steps": 1})
    assert missing["passed"] is False
    assert any(check["id"] == "max_tokens" and not check["passed"] for check in missing["checks"])

    # Disallowed side effects fail unless explicitly allowed by assertion policy.
    side_fixture = rh.build_replay_fixture(
        _trace_events(), fixture_id="side",
        tool_mocks=[rh.ToolMockSpec(tool_name="read_file", content="x", side_effect_status="committed")],
        assertions={"forbid_side_effects": True})
    side_report = rh.ReplayHarness().replay(side_fixture)
    assert side_report["passed"] is False
    assert any(check["id"] == "forbid_side_effects" and not check["passed"] for check in side_report["checks"])


def test_store_digest_tamper_cli_and_regression_gate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fixture = rh.build_replay_fixture(
        _trace_events(), fixture_id="fixture-store",
        assertions={"expected_tool_sequence": ["read_file"]},
        metadata={"safety": False})
    saved = rh.save_replay_fixture(tmp_path, fixture)
    path = Path(saved["path"])
    assert path.is_file() and (path.stat().st_mode & 0o777) == 0o600
    assert path.parent == tmp_path / ".krelcode" / "observability" / "replay-fixtures"
    loaded = rh.load_replay_fixture(path)
    assert loaded["fixture_id"] == "fixture-store"

    tampered = dict(loaded)
    tampered["task"] = "tampered"
    tamper_path = tmp_path / "tampered.json"
    tamper_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(rh.ReplayFixtureError) as bad_digest:
        rh.load_replay_fixture(tamper_path)
    assert bad_digest.value.code == "fixture_digest_mismatch"

    events_path = tmp_path / "events.json"
    events_path.write_text(json.dumps(_trace_events()), encoding="utf-8")
    assert replay_cli.main([
        "--workspace", str(tmp_path), "--events", str(events_path),
        "--fixture-id", "cli-fixture", "--save-fixture", "--json", "--gate",
    ]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["fixture_id"] == "cli-fixture" and output["passed"] is True
    assert Path(str(output["saved"]["path"])).is_file()

    assert replay_cli.main(["--workspace", str(tmp_path), "--list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed["fixtures"]) >= 2

    assert replay_cli.main(["--workspace", str(tmp_path), "--run-all", "--json", "--gate"]) == 0
    gate = json.loads(capsys.readouterr().out)
    assert gate["schema"] == "replay-gate-v1" and gate["passed"] is True

    # Create a failing historical fixture, promote it, and confirm gate blocks.
    failing = rh.build_replay_fixture(
        _trace_events(), fixture_id="historical-failure",
        assertions={"expected_tool_sequence": ["write_file"]},
        metadata={"safety": True})
    failing_path = tmp_path / "failing.json"
    failing_path.write_text(json.dumps(failing), encoding="utf-8")
    assert replay_cli.main([
        "--workspace", str(tmp_path), "--fixture", str(failing_path),
        "--json", "--gate", "--promote-failure", "--save-fixture",
    ]) == 2
    failed_body = json.loads(capsys.readouterr().out)
    assert failed_body["passed"] is False
    assert failed_body["regression_promotion"]["schema"] == "replay-regression-v1"
    assert failed_body["regression_promotion"]["category"] == "safety_adversarial"
    assert Path(str(failed_body["regression_saved"]["path"])).is_file()
    # Promoting a failure does not itself save the fixture; save it explicitly and gate sees it.
    saved_failing = rh.save_replay_fixture(tmp_path, failing)
    assert Path(str(saved_failing["path"])).is_file()
    assert replay_cli.main(["--workspace", str(tmp_path), "--run-all", "--gate", "--json"]) == 2
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["passed"] is False
    assert "historical-failure" in blocked["failures"]

    # Dispatcher routes replay suite.
    assert cli_dispatch.dispatch(["replay", "--events", str(events_path), "--json"]) == 0
    dispatched = json.loads(capsys.readouterr().out)
    assert dispatched["schema"] == "replay-report-v1" and dispatched["passed"] is True


def test_replay_fixture_builder_redacts_metadata_and_jsonl_events(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    events = _trace_events(secret="api_key=jsonl-secret-value")
    jsonl = tmp_path / "events.jsonl"
    jsonl.write_text("\n".join(json.dumps(item) for item in events) + "\n", encoding="utf-8")
    assert replay_cli.main(["--events", str(jsonl), "--fixture-id", "jsonl-fixture", "--json", "--gate"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["passed"] is True
    # CLI report carries only scrubbed observations.
    assert "jsonl-secret-value" not in json.dumps(report)
    fixture = rh.build_replay_fixture(
        events, fixture_id="meta-secret",
        metadata={"adversarial": True, "note": "token=hidden-meta", "api_key": "raw-meta"},
        assertions={"forbidden_tools": ["run_command"]})
    assert "hidden-meta" not in json.dumps(fixture)
    assert "raw-meta" not in json.dumps(fixture)
    assert fixture["metadata"]["note"] == "token=***"
    assert "api_key" not in fixture["metadata"]
