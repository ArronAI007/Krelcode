"""Unified resource pressure, proactive compaction and terminal finalization."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from krelcode.contracts.application import ApplicationRequestFactory, TaskBudget
from krelcode.contracts.budget import BudgetAction
from krelcode.contracts.degradation import (
    ResourcePressureAction,
    ResourcePressurePolicy,
)
from krelcode.contracts.loop import LoopTerminationReason
from krelcode.contracts.runtime_ports import RuntimeSnapshot
from krelcode.contracts.tool import ToolContext
from krelcode.core.context_events import (
    ContextWarning,
    ResourcePressureDecided,
)
from krelcode.core.events import (
    ErrorClassified,
    RunFailed,
    TaskStateChanged,
)
from krelcode.core.settings import Settings
from krelcode.decision.agent.context.context_policy import (
    ResourcePressureController,
)
from krelcode.decision.agent.turn.assemble.budget import BudgetLedger
from krelcode.decision.agent.turn.assemble.budget_control import (
    handle_budget_gate,
)
from krelcode.decision.agent.turn.replay.loop_runner import TurnLoopRunner


class _FakeLLM:
    def __init__(self) -> None:
        self.fallback_enabled = False

    def set_fallback_enabled(self, enabled: bool) -> None:
        self.fallback_enabled = bool(enabled)


class _PressureHost:
    def __init__(
        self,
        tmp_path: Path,
        *,
        context_ratio: float = 0.0,
        micro_restored_ratio: float | None = None,
        compress_changed: bool = False,
        answer: str = "",
    ) -> None:
        self._current_turn_id = "turn-pressure"
        self.current_task_id = "task-pressure"
        self.application_request = ApplicationRequestFactory.from_input_source(
            "sdk", goal="long task")
        self.history: list[object] = []
        self.budget_ledger = BudgetLedger(
            TaskBudget(max_tokens=1000, max_cost_usd=10.0, timeout_seconds=100),
            model="mock",
        )
        self.context_ratio = context_ratio
        self.micro_restored_ratio = micro_restored_ratio
        self.compress_changed = compress_changed
        self.answer = answer
        self.user_input_port = None
        self.micro_calls = 0
        self.compress_calls = 0
        self.invalidated = 0
        self.events: list[object] = []
        self.llm = _FakeLLM()
        self._turn_tool_context = ToolContext(
            workspace_root=tmp_path,
            runtime=RuntimeSnapshot(
                features=frozenset({"browser", "memory"}),
                disabled_tools=frozenset(),
            ),
        )

    def _current_context_usage_ratio(self) -> float:
        return self.context_ratio

    def invalidate_tool_pool(self) -> None:
        self.invalidated += 1

    async def _emit(self, event: object) -> None:
        self.events.append(event)

    async def _record_observation(self, observation: object) -> None:
        del observation

    async def microcompact_tools(self, *, trigger: str = "manual") -> object:
        del trigger
        self.micro_calls += 1
        changed = self.micro_restored_ratio is not None
        if changed:
            self.context_ratio = float(self.micro_restored_ratio or 0.0)
        return SimpleNamespace(changed=changed)

    async def compress_context(
        self,
        *,
        force: bool = False,
        focus: str = "",
        **kwargs: object,
    ) -> bool:
        del force, focus, kwargs
        self.compress_calls += 1
        if self.compress_changed:
            self.context_ratio = 0.5
        return self.compress_changed

    async def request_user_input(
        self,
        prompt: str,
        options: tuple[str, ...] = (),
        *,
        allow_free_text: bool = True,
    ) -> str:
        del prompt, options, allow_free_text
        return self.answer


def test_settings_unify_resource_and_context_thresholds() -> None:
    defaults = Settings.from_config({})
    assert defaults.context.background_compact is True
    assert defaults.context.background_compact_ratio == 0.72
    assert defaults.context.pressure_trigger_ratio == 0.70
    assert defaults.runtime.dynamic_degradation is True
    assert defaults.runtime.resource_pressure_ratio == 0.70
    assert defaults.runtime.resource_pressure_critical_ratio == 0.90

    configured = Settings.from_config({
        "context": {
            "background_compact": False,
            "background_compact_ratio": 0.6,
            "pressure_trigger_ratio": 0.65,
        },
        "runtime": {
            "dynamic_degradation": False,
            "resource_pressure_ratio": 0.68,
            "resource_pressure_critical_ratio": 0.92,
        },
    })
    assert configured.context.background_compact is False
    assert configured.context.background_compact_ratio == 0.6
    assert configured.context.pressure_trigger_ratio == 0.65
    assert configured.runtime.dynamic_degradation is False
    assert configured.runtime.resource_pressure_ratio == 0.68
    assert configured.runtime.resource_pressure_critical_ratio == 0.92


def test_proactive_context_pressure_microcompacts_at_70_percent(
    tmp_path: Path,
) -> None:
    host = _PressureHost(
        tmp_path, context_ratio=0.75, micro_restored_ratio=0.45)
    controller = ResourcePressureController(ResourcePressurePolicy())
    decision = asyncio.run(controller.evaluate(host))
    assert decision.action is ResourcePressureAction.MICROCOMPACT
    assert decision.compaction_changed is True
    assert decision.headroom_restored is True
    assert host.micro_calls == 1
    assert host.compress_calls == 0
    assert any(
        isinstance(event, ResourcePressureDecided)
        and event.action == "microcompact"
        for event in host.events
    )


def test_compaction_insufficient_escalates_then_restores_headroom(
    tmp_path: Path,
) -> None:
    host = _PressureHost(
        tmp_path, context_ratio=0.95, compress_changed=False, answer="continue")
    controller = ResourcePressureController(ResourcePressurePolicy(
        allow_stale_cache=True))
    first = asyncio.run(controller.evaluate(host))
    assert first.action is ResourcePressureAction.MODEL_FALLBACK
    assert getattr(host, "_resource_pressure_active", False) is True
    assert host.micro_calls == 1
    assert host.compress_calls == 1

    # Second round: compaction still insufficient -> feature reduction (L2).
    second = asyncio.run(controller.evaluate(host))
    assert second.action is ResourcePressureAction.FEATURE_REDUCTION
    assert host._turn_tool_context.runtime.features == frozenset({"memory"})
    assert "browser_open" in host._turn_tool_context.runtime.disabled_tools
    assert host.invalidated >= 1

    # Third round: human approval (L3), user chooses continue.
    third = asyncio.run(controller.evaluate(host))
    assert third.action is ResourcePressureAction.HUMAN_APPROVAL
    assert third.requires_user is False
    assert third.metadata.get("human_approved") is True

    # Fourth round: stale cache (L4) dynamically enabled on provider.
    fourth = asyncio.run(controller.evaluate(host))
    assert fourth.action is ResourcePressureAction.STALE_CACHE
    assert host.llm.fallback_enabled is True

    # Fifth round: ladder exhausted -> explicit partial delivery.
    fifth = asyncio.run(controller.evaluate(host))
    assert fifth.action is ResourcePressureAction.PARTIAL_DELIVERY
    assert fifth.stop is True

    # Headroom restored -> features/provider roll back and state resets.
    host.context_ratio = 0.40
    restored = asyncio.run(controller.evaluate(host))
    assert restored.action is ResourcePressureAction.STABLE
    assert restored.headroom_restored is True
    assert host._turn_tool_context.runtime.features == frozenset({
        "browser", "memory"})
    assert host.llm.fallback_enabled is False
    assert getattr(host, "_resource_pressure_active", False) is False


def test_hard_context_pressure_fails_closed(tmp_path: Path) -> None:
    host = _PressureHost(tmp_path, context_ratio=1.05)
    controller = ResourcePressureController(ResourcePressurePolicy())
    decision = asyncio.run(controller.evaluate(host))
    assert decision.action is ResourcePressureAction.FAIL_CLOSED
    assert decision.stop is True
    assert decision.requires_user is True


def test_budget_pressure_gate_activates_model_fallback(tmp_path: Path) -> None:
    host = _PressureHost(tmp_path, context_ratio=0.0)
    controller = ResourcePressureController(ResourcePressurePolicy())
    host.resource_pressure_controller = controller
    host.budget_ledger.set_tokens(740)
    snapshot = asyncio.run(handle_budget_gate(host))  # type: ignore[arg-type]
    assert snapshot.action in {BudgetAction.CONTINUE, BudgetAction.CONVERGE}
    decision = getattr(host, "resource_pressure_last_decision", None)
    assert decision is not None
    assert decision.action is ResourcePressureAction.MODEL_FALLBACK
    assert getattr(host, "_resource_pressure_active", False) is True


def test_background_compact_failure_is_visible() -> None:
    from krelcode.core.events import EventBus
    from krelcode.decision.agent.context.compact_scheduler import (
        BackgroundCompactScheduler,
    )
    from krelcode.core.messages import Message

    class BrokenManager:
        high_watermark_tokens = 100
        last_compact_result = None

        async def maybe_compress(self, history, **kwargs):
            del history, kwargs
            raise RuntimeError("summary provider down")

    async def scenario() -> None:
        bus = EventBus()
        events = []
        bus.subscribe(events.append)
        scheduler = BackgroundCompactScheduler(
            [Message.user("a"), Message.assistant("b")],
            BrokenManager(),
            bus=bus,
            trigger_ratio=0.01,
        )
        assert scheduler.schedule(current_turn_id="turn-1")
        report = await scheduler.wait()
        assert report is not None
        assert report.discarded_reason == "compaction_failed"
        assert "RuntimeError" in report.error
        assert any(isinstance(event, ContextWarning) for event in events)
        await scheduler.close()

    asyncio.run(scenario())


def test_partial_failure_finalizer_saves_checkpoint_before_terminal_events(
    tmp_path: Path,
) -> None:
    order: list[str] = []
    host = _PressureHost(tmp_path)
    host._turn_abort_signal = SimpleNamespace(cancel=lambda *a, **k: None)

    class CheckpointCoordinator:
        async def capture_progress(self, *, phase, turn_id, include_workspace):
            del turn_id
            order.append(f"checkpoint:{phase}:{include_workspace}")
            return "ckpt-1"

    host.context_checkpoint_coordinator = CheckpointCoordinator()
    host.middleware_pipeline = None

    async def record_turn_error(error: str, source: str) -> None:
        del error, source
        order.append("record_error")

    host._record_turn_error = record_turn_error

    async def emit(event: object) -> None:
        host.events.append(event)
        order.append(type(event).__name__)

    host._emit = emit
    runner = TurnLoopRunner(
        host=host, turn_id="turn-partial", max_steps=3, token_budget=None)
    try:
        asyncio.run(runner._fail(
            LoopTerminationReason.PARTIAL_DELIVERY,
            "partial result delivered",
            source="budget",
        ))
    except Exception:
        pass
    assert order[0] == "checkpoint:partial:True"
    state_event = next(
        event for event in host.events
        if isinstance(event, TaskStateChanged))
    assert state_event.state == "partial"
    assert state_event.metadata["partial"] is True
    assert any(isinstance(event, ErrorClassified) for event in host.events)
    assert any(isinstance(event, RunFailed) for event in host.events)
