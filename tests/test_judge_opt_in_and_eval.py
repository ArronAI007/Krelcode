"""Judge opt-in, provider audit, regression corpus, AgentRx adapter and non-blocking contracts."""

from __future__ import annotations

import argparse
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from krelcode.core.settings import Settings
from krelcode.interfaces.webui import DiagnosisService
from krelcode.interfaces.webui.server import DashboardHTTPServer
from krelcode.interfaces.webui.store import DashboardStore
from krelcode.observability.models import EventEnvelope, RunManifest
from krelcode.state.session.judge import (
    DiagnosisJudgeService,
    JudgeError,
    available_judge_providers,
)
from krelcode.state.session.judge_eval import (
    annotate_regression_case,
    build_regression_case_record,
    build_regression_corpus,
    evaluate_judge_on_regression_cases,
    load_calibration_from_regression_cases,
    write_regression_case,
)

TOKEN = "TEST-TOKEN-JUDGE"


def _ev(seq: int, name: str, kind: str, payload: dict[str, object] | None = None) -> dict[str, object]:
    return {
        "run_id": "run-judge", "sequence": seq, "timestamp": 10.0 + seq,
        "event_id": f"e-{seq}", "trace_id": "t" * 32, "session_id": "session-judge",
        "turn_id": "turn-1", "kind": kind, "name": name, "span_id": f"s{seq}",
        "parent_span_id": "", "payload": payload or {},
    }


def _events(*, secret: str = "") -> list[dict[str, object]]:
    failure_reason = f"api_key={secret}" if secret else "tool failed"
    return [
        _ev(1, "run_started", "run", {"task_id": "task-1"}),
        _ev(2, "model_request", "model", {"model": "m", "provider": "p"}),
        _ev(3, "tool_call_started", "tool", {"tool_call": {"id": "c1", "name": "run_command", "arguments": {"command": "pytest"}}}),
        _ev(4, "tool_call_completed", "tool", {"is_error": True, "error": failure_reason, "tool_name": "run_command", "reason": failure_reason}),
        _ev(5, "run_failed", "run", {"status": "failed", "termination": "error"}),
    ]


def _success_events() -> list[dict[str, object]]:
    return [
        _ev(1, "run_started", "run", {"task_id": "task-1"}),
        _ev(2, "model_request", "model", {"model": "m", "provider": "p"}),
        _ev(3, "tool_call_started", "tool", {"tool_call": {"id": "c1", "name": "run_command", "arguments": {"command": "pytest"}}}),
        _ev(4, "tool_call_completed", "tool", {"is_error": False, "tool_name": "run_command"}),
        _ev(5, "run_finished", "run", {"status": "ok", "termination": "completed"}),
    ]


def _write_run(workspace: Path, events: list[dict[str, object]], run_id: str = "run-judge") -> None:
    run_dir = workspace / ".krelcode" / "observability" / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = RunManifest(
        run_id=run_id, started_at=time.time(), workspace_root=str(workspace),
        code_version="test", provider="mock", model="mock", run_mode="test",
        permission_mode="default", config_hash="c", tool_catalog_hash="t",
        session_id="session-judge")
    (run_dir / "manifest.json").write_text(json.dumps(manifest.to_dict()), encoding="utf-8")
    envelopes = [EventEnvelope(
        run_id=run_id, sequence=int(item["sequence"]),
        timestamp=float(item["timestamp"]), source_timestamp=float(item["timestamp"]),
        observed_at=float(item["timestamp"]), event_id=str(item["event_id"]),
        trace_id=str(item["trace_id"]), session_id="session-judge", turn_id="turn-1",
        kind=str(item["kind"]), name=str(item["name"]), payload=dict(item["payload"]),
        span_id=str(item["span_id"]), parent_span_id=str(item["parent_span_id"]),
    ) for item in events]
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(item.to_dict()) for item in envelopes) + "\n", encoding="utf-8")


def test_judge_is_opt_in_by_default_everywhere(tmp_path: Path) -> None:
    settings = Settings.from_config({})
    assert settings.judge.enabled is False
    assert settings.judge.provider == "rubric"
    assert settings.judge.max_calls_per_run == 5
    configured = Settings.from_config({"judge": {
        "enabled": True, "provider": "strict-rubric", "prompt_version": "judge-test-v2",
        "max_calls_per_run": 500, "cache_ttl_seconds": 60, "timeout_seconds": 2.5,
    }})
    assert configured.judge.enabled is True
    assert configured.judge.provider == "strict-rubric"
    assert configured.judge.prompt_version == "judge-test-v2"
    assert configured.judge.max_calls_per_run == 100
    assert configured.judge.timeout_seconds == 2.5

    service = DiagnosisJudgeService(tmp_path)
    assert service.enabled is False
    with pytest.raises(JudgeError) as captured:
        service.judge_run("run-judge", _events())
    assert captured.value.code == "judge_disabled"

    _write_run(tmp_path, _events())
    store = DashboardStore(tmp_path)
    instance = DashboardHTTPServer(("127.0.0.1", 0), store, TOKEN)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        request = urllib.request.Request(
            f"{base}/api/v1/runs/run-judge/failure-diagnosis?token={TOKEN}",
            data=json.dumps({"action": "judge"}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with pytest.raises(urllib.error.HTTPError) as captured_http:
            urllib.request.urlopen(request, timeout=5)
        assert captured_http.value.code == 403
        body = json.loads(captured_http.value.read().decode("utf-8"))
        assert body["code"] == "judge_disabled"
    finally:
        instance.shutdown()
        thread.join(timeout=5)


def test_judge_provider_audit_cache_binding_and_hard_budget(tmp_path: Path) -> None:
    assert available_judge_providers() == ("rubric", "strict-rubric")
    with pytest.raises(JudgeError) as unknown:
        DiagnosisJudgeService(tmp_path, enabled=True, provider_spec="does-not-exist")
    assert unknown.value.code == "judge_provider_unknown"

    calls = {"n": 0}

    class Provider:
        name = "custom-provider"
        version = "2.1"
        def judge(self, packet):
            calls["n"] += 1
            return {
                "findings": [{"mode": "goal_drift", "sequence": 1, "confidence": 0.9,
                              "evidence_refs": ["seq:1"], "rationale": "api_key=sk-very-secret"}],
                "ranked_root_causes": [{"mode": "goal_drift", "sequence": 1,
                                        "confidence": 0.9, "evidence_refs": ["seq:1"],
                                        "reason": "top"}],
            }

    service = DiagnosisJudgeService(
        tmp_path, enabled=True, provider=Provider(), prompt_version="judge-test-v2",
        max_calls_per_run=500, cache_ttl_seconds=3600)
    assert service.max_calls_per_run == 100
    assert service.budget_clamped is True
    events = _events()
    diagnosis = {"collaboration_findings": [], "constraint_checks": [], "root_cause_candidates": []}
    result = service.judge_run("run-judge", events, diagnosis=diagnosis, force=True)
    assert result["provider"] == "custom-provider"
    assert result["provider_version"] == "2.1"
    assert result["prompt_version"] == "judge-test-v2"
    assert result["cache_binding"] == {
        "source_digest": result["source_digest"], "provider": "custom-provider",
        "prompt_version": "judge-test-v2"}
    assert result["cache"]["hit"] is False
    assert result["budget"]["max"] == 100
    assert result["budget"]["hard_cap"] == 100
    assert result["budget"]["clamped"] is True
    assert result["blocking"] is False and result["can_block_repair"] is False
    assert result["authority_scope"] == "advisory_only"
    assert result["deterministic_verdicts_unchanged"] is True
    assert result["advisory"]["blocking"] is False
    assert calls["n"] == 1

    cached = service.judge_run("run-judge", events, diagnosis=diagnosis)
    assert cached["cached"] is True and cached["cache"]["hit"] is True
    assert calls["n"] == 1

    other_prompt = DiagnosisJudgeService(
        tmp_path, enabled=True, provider=Provider(), prompt_version="judge-test-v3",
        max_calls_per_run=5)
    changed = other_prompt.judge_run("run-judge", events, diagnosis=diagnosis, force=True)
    assert changed["cache_key"] != result["cache_key"]
    assert changed["cache"]["hit"] is False and calls["n"] == 2

    audit_path = tmp_path / ".krelcode" / "observability" / "judgements" / "audit.jsonl"
    audit_lines = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(audit_lines) >= 3
    assert all(item["schema"] == "judge-audit-v1" for item in audit_lines)
    assert any(item["outcome"] == "cached" for item in audit_lines)
    assert any(item["prompt_version"] == "judge-test-v2" for item in audit_lines)
    assert "sk-very-secret" not in audit_path.read_text(encoding="utf-8")

    tight = DiagnosisJudgeService(tmp_path, enabled=True, provider=Provider(), max_calls_per_run=1)
    tight.judge_run("run-tight", events, diagnosis=diagnosis)
    with pytest.raises(JudgeError) as exhausted:
        tight.judge_run("run-tight", events, diagnosis=diagnosis, force=True)
    assert exhausted.value.code == "judge_budget_exhausted"
    assert "hard_cap=100" in str(exhausted.value)


def _write_labeled_case(
    workspace: Path, case_id: str, *,
    critical_mode: str = "no_progress",
    expected_mode: str = "goal_drift",
    judge_mode: str | None = "goal_drift",
) -> None:
    events = _events(secret="sk-regression-secret")
    diagnosis = {
        "critical": {"mode": critical_mode, "sequence": 1, "span_id": "s1"},
        "constraint_checks": [{"constraint_id": "run.terminal", "verdict": "violated",
                               "evidence": ["seq:5"], "detail": "failed"}],
        "symptoms": [],
    }
    record = build_regression_case_record(
        run_id="run-judge", events=events, diagnosis=diagnosis, case_id=case_id)
    if judge_mode is not None:
        record["judge_report"] = {"provider": "recorded-judge", "findings": [
            {"mode": judge_mode, "sequence": 1, "confidence": 0.9, "evidence_refs": ["seq:1"]}],
            "ranked_root_causes": []}
    write_regression_case(workspace, record)
    annotate_regression_case(workspace, case_id, expected_mode, 1, "s1",
                             annotator="tester", notes="human reviewed")


def test_regression_corpus_labels_lift_and_quality_gate(tmp_path: Path) -> None:
    _write_labeled_case(tmp_path, "case-1")
    _write_labeled_case(tmp_path, "case-2")
    corpus = build_regression_corpus(tmp_path)
    assert corpus["schema"] == "regression-corpus-v1"
    assert corpus["case_count"] == 2
    assert corpus["labeled_count"] == 2
    assert corpus["human_labeled_count"] == 2
    assert corpus["trajectory_case_count"] == 2
    assert corpus["label_coverage"] == 1.0
    assert corpus["trajectory_coverage"] == 1.0
    assert corpus["modes"] == {"goal_drift": 2}
    assert any(case["case_id"] == "case-1" for case in corpus["cases"])

    record = json.loads((tmp_path / ".krelcode" / "observability" / "regression-cases" / "case-1.json").read_text(encoding="utf-8"))
    assert record["labels"]["source"] == "human"
    assert record["labels"]["annotated_by"] == "tester"
    assert len(record["trajectory"]) == 5
    assert "sk-regression-secret" not in json.dumps(record["trajectory"])
    assert all(row["evidence_refs"] for row in record["trajectory"])

    evaluated = evaluate_judge_on_regression_cases(tmp_path)
    assert evaluated["schema"] == "judge-regression-eval-v1"
    assert evaluated["case_count"] == 2
    assert evaluated["verdict"] == "judge_improves"
    assert evaluated["judge_helps"] is True
    assert evaluated["lift"]["exact_accuracy"] > 0
    assert sorted(evaluated["improved_cases"]) == ["case-1", "case-2"]
    assert evaluated["quality_gate"]["passed"] is False
    assert "small_sample" in evaluated["quality_gate"]["warnings"]
    assert evaluated["blocking"] is False and evaluated["can_block_repair"] is False
    assert evaluated["view"]["view_kind"] == "derived"
    assert evaluated["provenance"]["authoritative"] is False

    calibration = load_calibration_from_regression_cases(tmp_path)
    assert calibration["source"] == "regression_cases"
    assert calibration["exact_accuracy"] == 1.0
    assert calibration["corpus_quality"]["human_labeled_count"] == 2

    # Provider-backed evaluation can run on the scrubbed trajectory (explicitly opt-in).
    generated = evaluate_judge_on_regression_cases(
        tmp_path, provider_spec="rubric", use_recorded=False)
    assert generated["schema"] == "judge-regression-eval-v1"
    assert generated["generated_judge_reports"] == 2
    assert generated["skipped_count"] == 0
    assert generated["provenance"]["authoritative"] is False


def test_judge_cannot_block_repair_and_is_absent_from_turn_loop(tmp_path: Path) -> None:
    baseline = _events()
    candidate = _success_events()
    service = DiagnosisService(tmp_path)
    plan_before = service.plan_repair("run-judge", baseline, persist=False)
    validation_before = service.validate_repair(
        "run-judge", baseline, candidate_events=candidate,
        approval=True, persist=False)

    class NegativeJudge:
        name = "negative-judge"
        def judge(self, packet):
            return {"findings": [{"mode": "goal_drift", "sequence": 1, "confidence": 0.99,
                                  "evidence_refs": ["seq:1"], "rationale": "reject repair"}],
                    "ranked_root_causes": []}

    judge = DiagnosisJudgeService(tmp_path, enabled=True, provider=NegativeJudge())
    report = judge.judge_run("run-judge", baseline, diagnosis={"critical": {"mode": "no_progress", "sequence": 1}})
    assert report["blocking"] is False and report["can_block_repair"] is False
    assert report["deterministic_verdicts_unchanged"] is True
    assert report["authority_scope"] == "advisory_only"

    plan_after = service.plan_repair("run-judge", baseline, persist=False)
    validation_after = service.validate_repair(
        "run-judge", baseline, candidate_events=candidate,
        approval=True, persist=False)
    for key in ("fix_id", "target", "mutation", "default_mode", "approval_required",
                "requires_isolated_workspace", "side_effect_review_required", "execution_requires"):
        assert plan_after[key] == plan_before[key]
    for key in ("fix_id", "validation_status", "fix_validated", "reason",
                "before", "after", "deltas", "errors"):
        assert validation_after[key] == validation_before[key]

    root = Path(__file__).resolve().parents[1] / "src" / "krelcode" / "decision" / "agent" / "turn"
    forbidden = ("DiagnosisJudgeService", "run_parallel_judges", "state.session.judge")
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not any(token in text for token in forbidden), path


def test_agentrx_adapter_and_benchmark_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from krelcode.scheduling.benchmarks import agentrx_adapter, cli_dispatch, judge_benchmark

    _write_labeled_case(tmp_path, "case-agentrx")
    corpus = agentrx_adapter.build_agentrx_corpus(tmp_path)
    assert corpus["schema"] == "agentrx-corpus-v1"
    assert corpus["adapter_version"] == "agentrx-adapter-v1"
    assert corpus["case_count"] == 1
    case = corpus["cases"][0]
    assert case["schema"] == "agentrx-case-v1"
    assert len(case["trajectory"]) == 5
    assert case["trajectory"][0]["role"] == "system"
    assert case["trajectory"][2]["role"] == "tool"
    assert case["trajectory"][2]["evidence_refs"] == ["seq:3", "span:s3", "event:e-3"]
    assert case["expected_root_cause"]["mode"] == "goal_drift"
    assert case["expected_root_cause"]["sequence"] == 1
    assert case["constraints"][0]["constraint_id"] == "run.terminal"
    assert case["provenance"]["authoritative"] is False
    assert case["view"]["view_kind"] == "derived"
    assert "sk-regression-secret" not in json.dumps(case)

    exported = agentrx_adapter.export_agentrx_corpus(tmp_path)
    output = Path(str(exported["path"]))
    assert output.is_file()
    lines = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1 and lines[0]["case_id"] == "case-agentrx"

    assert agentrx_adapter.main(["--workspace", str(tmp_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "agentrx-corpus-v1" and payload["case_count"] == 1

    assert judge_benchmark.main(["--workspace", str(tmp_path), "--json"]) == 0
    judged = json.loads(capsys.readouterr().out)
    assert judged["schema"] == "judge-regression-eval-v1"
    assert judged["case_count"] == 1

    assert cli_dispatch.dispatch(["agentrx", "--workspace", str(tmp_path)]) == 0
    assert "Krelcode AgentRx Adapter" in capsys.readouterr().out
    assert cli_dispatch.dispatch(["judge", "--workspace", str(tmp_path), "--corpus-only"]) == 0
    assert "regression-corpus-v1" in capsys.readouterr().out


def test_webui_judge_options_follow_judge_config_and_http_annotation(tmp_path: Path) -> None:
    from krelcode.interfaces.webui.service import WebUIOptions
    options = WebUIOptions.from_args_and_config(
        argparse.Namespace(webui=None),
        {"judge": {"enabled": True, "provider": "strict-rubric",
                   "prompt_version": "judge-ui-v2", "max_calls_per_run": 7,
                   "cache_ttl_seconds": 120, "timeout_seconds": 3.0}},
        interactive=False)
    assert options.judge_enabled is True
    assert options.judge_provider == "strict-rubric"
    assert options.judge_prompt_version == "judge-ui-v2"
    assert options.judge_max_calls_per_run == 7
    assert options.judge_cache_ttl_seconds == 120
    assert options.judge_timeout_seconds == 3.0
    default = WebUIOptions.from_args_and_config(
        argparse.Namespace(webui=None), {}, interactive=False)
    assert default.judge_enabled is False

    _write_labeled_case(tmp_path, "case-http")
    _write_run(tmp_path, _events())
    store = DashboardStore(tmp_path)
    instance = DashboardHTTPServer(("127.0.0.1", 0), store, TOKEN)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        request = urllib.request.Request(
            f"{base}/api/v1/runs/run-judge/failure-diagnosis?token={TOKEN}",
            data=json.dumps({"action": "annotate_regression", "case_id": "case-http",
                             "expected_mode": "no_progress", "expected_sequence": 2,
                             "annotator": "http-test", "notes": "override"}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
        assert body["case_id"] == "case-http"
        assert body["labels"]["source"] == "human"
        assert body["labels"]["annotated_by"] == "http-test"
        assert body["labels"]["expected_mode"] == "no_progress"
    finally:
        instance.shutdown()
        thread.join(timeout=5)
