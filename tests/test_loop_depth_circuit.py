"""Agent loop depth statistics and circuit breaker status exposure."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from krelcode.core.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerConfig,
)
from krelcode.core.layout import WorkspaceLayout
from krelcode.interfaces.webui.store import DashboardStore
from krelcode.observability.models import EventEnvelope, RunManifest
from krelcode.observability.tool_diagnostics import build_loop_depth_report
from krelcode.scheduling.bootstrap.composition.webui_live import build_live_status
from krelcode.scheduling.gateway.health import LocalProviderHealth


def _event(
    run_id: str,
    name: str,
    payload: dict[str, object],
    sequence: int,
) -> EventEnvelope:
    return EventEnvelope(
        run_id=run_id,
        sequence=sequence,
        timestamp=100.0 + sequence,
        kind="event",
        name=name,
        payload=payload,
    )


def test_loop_depth_report_aggregates_steps_percentiles_and_transitions() -> None:
    events = (
        _event("run-a", "step_started", {"step": 1}, 1),
        _event("run-a", "step_started", {"step": 2}, 2),
        _event("run-a", "step_started", {"step": 3}, 3),
        _event("run-a", "loop_phase_changed", {"phase": "planning"}, 4),
        _event("run-a", "loop_phase_changed", {"phase": "acting"}, 5),
        _event("run-b", "step_started", {"step": 1}, 1),
        _event("run-b", "loop_phase_changed", {"phase": "observing"}, 2),
        _event("run-c", "step_started", {"step": 1}, 1),
        _event("run-c", "step_started", {"step": 2}, 2),
        _event("run-c", "step_started", {"step": 3}, 3),
        _event("run-c", "step_started", {"step": 4}, 4),
        _event("run-c", "error_classified", {
            "source": "max_steps",
            "code": "max_steps",
            "reason": "steps 4/4",
        }, 5),
    )
    report = build_loop_depth_report(events)
    assert report.runs == 3
    assert report.total_steps == 8
    assert report.max_depth == 4
    assert round(report.average_depth, 3) == round(8 / 3, 3)
    assert report.p50_depth == 3.0
    assert report.p95_depth > 3.0
    assert report.p99_depth >= report.p95_depth
    assert report.phase_transitions == 3
    assert report.phase_counts == {
        "acting": 1, "observing": 1, "planning": 1,
    }
    assert report.max_steps_hits == 1
    payload = report.to_dict()
    assert payload["p50_depth"] == 3.0
    assert payload["max_steps_hits"] == 1


def test_dashboard_store_exposes_loop_depth(tmp_path: Path) -> None:
    layout = WorkspaceLayout.for_workspace(tmp_path)
    run_dir = layout.observability_runs / "run-depth"
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(json.dumps(RunManifest(
        run_id="run-depth",
        started_at=99.0,
        workspace_root=str(tmp_path),
        code_version="1",
        provider="openai",
        model="gpt-5",
        run_mode="test",
        permission_mode="default",
        config_hash="c",
        tool_catalog_hash="t",
    ).to_dict()), encoding="utf-8")
    envelopes = (
        _event("run-depth", "step_started", {"step": 1}, 1),
        _event("run-depth", "step_started", {"step": 2}, 2),
        _event("run-depth", "loop_phase_changed", {"phase": "acting"}, 3),
    )
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(item.to_dict()) for item in envelopes) + "\n",
        encoding="utf-8",
    )
    payload = DashboardStore(tmp_path).loop_depth()
    assert payload["runs"] == 1
    assert payload["max_depth"] == 2
    assert payload["phase_counts"] == {"acting": 1}


def test_circuit_breaker_snapshots_and_live_status_expose_states() -> None:
    breaker = CircuitBreaker(CircuitBreakerConfig(
        failure_threshold=2,
        recovery_timeout=30.0,
    ), clock=lambda: 10.0)
    breaker.record_failure("tool:local:run_command")
    breaker.record_failure("tool:local:run_command")
    snapshot = breaker.snapshot("tool:local:run_command")
    assert snapshot.to_dict()["state"] == "open"
    assert snapshot.consecutive_failures == 2
    assert len(breaker.snapshots()) == 1

    health = LocalProviderHealth(failure_threshold=1)
    health.record_failure("openai", TimeoutError("timeout"))
    provider_snapshots = health.snapshots()
    assert len(provider_snapshots) == 1
    assert provider_snapshots[0].key == "openai"
    assert provider_snapshots[0].state.value == "open"

    health_for_live = LocalProviderHealth(failure_threshold=1)
    health_for_live.record_failure("openai", TimeoutError("timeout"))
    tool_breaker = CircuitBreaker(CircuitBreakerConfig(failure_threshold=1))
    tool_breaker.record_failure("tool:local:run_command")
    llm = SimpleNamespace(
        name="openai", model="gpt-5", health=health_for_live)
    runtime = SimpleNamespace(permission_mode="default", session_id="s-1")
    core = SimpleNamespace(
        llm=llm,
        tool_context=SimpleNamespace(runtime=runtime),
        execution_runtime=SimpleNamespace(breaker=tool_breaker),
        subagents=None,
    )
    loop = SimpleNamespace(
        services=SimpleNamespace(core=core),
        _turn_prepared=False,
        _current_turn_id="",
        current_task_id="",
        _token_total=0,
        history=[],
    )
    status = build_live_status(loop)()
    breakers = status["circuit_breakers"]
    assert isinstance(breakers, list)
    by_scope = {item["scope"]: item for item in breakers}
    assert by_scope["provider"]["key"] == "openai"
    assert by_scope["provider"]["state"] == "open"
    assert by_scope["tool_runtime"]["key"] == "tool:local:run_command"
    assert by_scope["tool_runtime"]["state"] == "open"
