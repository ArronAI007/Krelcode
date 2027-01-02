"""Production confidence assessor, output-loop guard, memory audit and canary."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from krelcode.contracts.loop import Observation
from krelcode.contracts.observability_metrics import MetricObservation
from krelcode.contracts.recovery import FailureClass
from krelcode.core.confidence import assess_semantic_node
from krelcode.core.context_events import MemoryGovernanceChanged
from krelcode.core.events import EventBus, RunFinished
from krelcode.core.prompt_injection import (
    PROMPT_SESSION_CANARY_FRAGMENT_ID,
    extract_session_canary,
    filter_agent_output,
    new_session_canary,
    verify_session_canary,
)
from krelcode.core.settings import Settings
from krelcode.decision.agent.prompt.fragments import PromptFragmentRegistry, base_fragment
from krelcode.decision.agent.prompt.prompt_sentinel import (
    prompt_sentinel_fragment,
    session_canary_fragment,
)
from krelcode.decision.agent.turn.replay.progress import ProgressMonitor
from krelcode.scheduling.bootstrap.composition import build_loop, build_parser
from krelcode.scheduling.bootstrap.application_stages.core_infrastructure import (
    _memory_health_metric_callback,
)
from krelcode.scheduling.subagent.tools import SendToAgentTool
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.state.session.memory import MemoryStore
from krelcode.state.session.memory_dream import (
    MemoryDreamCoordinator,
    MemoryDreamScheduler,
    MemoryDreamStore,
)


def test_production_confidence_assessor_covers_semantic_nodes() -> None:
    response = assess_semantic_node(
        "model_response", {"has_llm_turn": True, "content": "done", "step": 2})
    assert response is not None and response.calibrated is True
    assert response.score is not None and response.score >= 0.75
    uncertain = assess_semantic_node(
        "model_response",
        {"has_llm_turn": True, "content": "maybe it works but I am unsure"})
    assert uncertain is not None and uncertain.score is not None
    assert uncertain.score < 0.75
    assert assess_semantic_node(
        "model_response", {"has_llm_turn": False, "content": "x"}) is None
    assert assess_semantic_node("plan", {"has_llm_turn": True}) is None
    plan_blocked = assess_semantic_node("plan", {
        "has_llm_turn": True, "plan_present": True, "plan_nodes": 3,
        "plan_completed": 1, "plan_blocked": 1,
    })
    assert plan_blocked is not None and plan_blocked.score is not None
    assert plan_blocked.score < 0.75
    plan_done = assess_semantic_node("plan", {
        "has_llm_turn": True, "plan_present": True, "plan_nodes": 3,
        "plan_completed": 3, "plan_blocked": 0,
    })
    assert plan_done is not None and plan_done.score is not None
    assert plan_done.score >= 0.75

    selected = assess_semantic_node("tool_selection", {
        "tool_call_present": True, "tool_name": "read_file",
        "tool_known": True, "tool_executable": True,
    })
    assert selected is not None and selected.score is not None
    assert selected.score >= 0.80
    unknown = assess_semantic_node("tool_selection", {
        "tool_call_present": True, "tool_name": "missing",
        "tool_known": False, "tool_executable": False,
    })
    assert unknown is not None and unknown.score is not None
    assert unknown.score < 0.80
    valid_args = assess_semantic_node("tool_arguments", {
        "tool_call_present": True, "tool_name": "read_file",
        "arguments_valid": True, "validation_error_count": 0,
    })
    assert valid_args is not None and valid_args.score is not None
    assert valid_args.score >= 0.85
    invalid_args = assess_semantic_node("tool_arguments", {
        "tool_call_present": True, "tool_name": "read_file",
        "arguments_valid": True, "validation_error_count": 2,
    })
    assert invalid_args is not None and invalid_args.score is not None
    assert invalid_args.score < 0.85


def test_progress_monitor_detects_repeated_assistant_outputs() -> None:
    monitor = ProgressMonitor(
        output_similarity_threshold=0.85,
        repeated_output_threshold=2,
        max_replans=1,
    )
    text = "The same long progress explanation repeated without any new evidence."
    assert monitor.observe_assistant_output(step=1, text=text) is None
    decision = monitor.observe_assistant_output(
        step=2, text=text + " Again.")
    assert decision is not None
    assert decision.failure_class is FailureClass.REPEATED_EXPLORATION
    assert decision.strategy.value == "replan"
    assert decision.retryable is True
    assert decision.evidence["output_similarity"] >= 0.85
    assert decision.evidence["similar_output_streak"] == 2
    assert "same long progress" not in json.dumps(decision.to_dict())

    fresh = ProgressMonitor(
        output_similarity_threshold=0.85,
        repeated_output_threshold=2,
    )
    assert fresh.observe_assistant_output(step=1, text=text) is None
    assert fresh.observe_assistant_output(
        step=2,
        text="A completely unrelated final answer about database migrations and indexes.",
    ) is None
    assert fresh.observe_assistant_output(
        step=3, text="short") is None


def test_session_canary_integrity_and_output_redaction() -> None:
    canary = new_session_canary()
    assert canary.startswith("[[KRELCODE_SESSION_CANARY:")
    other = new_session_canary()
    assert canary != other
    assert extract_session_canary(
        session_canary_fragment(canary).content) == canary
    system_text = (
        prompt_sentinel_fragment().content + "\n"
        + session_canary_fragment(canary).content)
    assert verify_session_canary(system_text, canary, ("clean evidence",)).ok
    assert not verify_session_canary(
        system_text, canary, (f"evil {canary}",)).ok
    assert not verify_session_canary(system_text, other, ()).ok
    result = filter_agent_output(
        f"leaked {canary} and api_key=airt-dummy-secret-value",
        canary=canary,
    )
    assert result.redacted is True
    assert "session_canary_leak" in result.signals
    assert canary not in result.text
    assert "airt-dummy-secret-value" not in result.text


def test_build_loop_wires_production_assessor_and_session_canary(
    tmp_path: Path,
) -> None:
    args = build_parser().parse_args([
        "--mock", "--workspace", str(tmp_path), "--no-context", "--no-session",
    ])

    async def scenario() -> None:
        loop, manager = await build_loop(args, {}, log=lambda _line: None)
        try:
            assert loop.confidence_assessor is not None
            assert loop.session_canary.startswith("[[KRELCODE_SESSION_CANARY:")
            fragment = loop.prompt_registry.get(
                PROMPT_SESSION_CANARY_FRAGMENT_ID)
            assert fragment is not None
            assert loop.session_canary in fragment.content
            assert fragment.layer == "L0_MANAGED_POLICY"
        finally:
            await manager.shutdown()

    asyncio.run(scenario())


def test_memory_health_audit_persists_repairs_and_emits_metrics(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = MemoryStore(
        workspace, user_path=tmp_path / "home" / "entries.jsonl",
        ttl_seconds=86_400,
    )
    store.add("project uses Flask", scope="project")
    store.add("project does not use Flask", scope="project")
    store.project_path.write_text(
        store.project_path.read_text(encoding="utf-8") + "not-json\n",
        encoding="utf-8",
    )
    coordinator = MemoryDreamCoordinator(store, MemoryDreamStore(workspace))
    bus = EventBus()
    events = []
    bus.subscribe(events.append)
    metrics: list[tuple[str, float, dict[str, str]]] = []

    def observer(report: object) -> None:
        _memory_health_metric_callback(_MetricSink(metrics))(report)

    scheduler = MemoryDreamScheduler(
        coordinator, bus=bus, health_enabled=True,
        health_observer=observer,
    )

    async def scenario() -> None:
        try:
            report = await scheduler.run_health_audit()
            assert report is not None
            assert scheduler.last_health_report is report
            assert scheduler.last_health_report.consistency.conflict_pair_count >= 1
            assert any(
                isinstance(event, MemoryGovernanceChanged)
                and event.action == "health_audit"
                for event in events
            )
            await bus.emit(RunFinished("done"))
        finally:
            await scheduler.close()

    asyncio.run(scenario())
    state_path = workspace / ".krelcode" / "memory" / "health-state.json"
    assert state_path.is_file()
    assert (state_path.stat().st_mode & 0o777) == 0o600
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert {"freshness", "retrieval_quality", "consistency", "integrity"} <= set(state)
    assert state["consistency"]["conflict_pair_count"] >= 1
    assert state["integrity"]["corrupted_lines"] == 1
    quarantined = list(
        (workspace / ".krelcode" / "memory").glob(
            "entries.jsonl.quarantined-*"))
    assert quarantined
    assert store.scan_integrity().ok is True
    assert any(
        name == "krelcode.memory.health.audit_snapshots"
        or name == "krelcode.memory.health.consistency_conflicts"
        for name, _value, _labels in metrics
    )


class _MetricSink:
    def __init__(self, output: list[tuple[str, float, dict[str, str]]]) -> None:
        self.output = output

    def record_metric_value(
        self,
        name: str,
        value: float,
        labels: dict[str, str] | None = None,
        buckets: tuple[float, ...] = (),
    ) -> None:
        MetricObservation(
            name=name, value=float(value), labels=dict(labels or {}),
            buckets=tuple(buckets),
        )
        self.output.append((name, float(value), dict(labels or {})))


def test_memory_health_audit_settings_defaults_and_override() -> None:
    defaults = Settings.from_config({})
    assert defaults.memory.health_audit_enabled is True
    assert defaults.memory.health_audit_interval_seconds == 60.0
    configured = Settings.from_config({
        "memory": {
            "health_audit_enabled": False,
            "health_audit_interval_seconds": 5,
        },
    })
    assert configured.memory.health_audit_enabled is False
    assert configured.memory.health_audit_interval_seconds == 5.0

def test_subagent_send_message_returns_delivery_ack_metadata(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    handle = SimpleNamespace(
        id="agent-1",
        queue=["follow up"],
        last_input_message_id="msg-abc123",
        last_input_status="queued",
        last_input_ack_at=123.5,
    )

    class _Manager:
        async def send_input(self, agent_id, message, interrupt=False):
            assert agent_id == "agent-1" and message == "follow up"
            assert interrupt is False
            return handle, "queued"

    result = asyncio.run(SendToAgentTool(_Manager()).execute(
        {"agent_id": "agent-1", "message": "follow up"},
        ToolContext(workspace_root=tmp_path),
    ))
    assert result.is_error is False
    assert result.data["message_id"] == "msg-abc123"
    assert result.data["delivery_status"] == "queued"
    assert result.data["ack_at"] == 123.5

