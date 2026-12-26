"""Declarative coding scenarios with isolated user and environment faults."""

from __future__ import annotations

import hashlib
import json
import tomllib
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Sequence, cast

from krelcode.contracts.tool import ToolContext, ToolResult
from .behavior_models import (
    BehaviorCheck,
    BehaviorMetric,
    BehaviorOutcome,
    ToolObservation,
    WorkspaceDiff,
)


class CodingFaultEffect(str, Enum):
    TIMEOUT_BEFORE_EXECUTION = "timeout_before_execution"
    TIMEOUT_AFTER_EXECUTION = "timeout_after_execution"
    TOOL_ERROR = "tool_error"


class FaultLifecycleStage(str, Enum):
    PLANNED = "planned"
    INJECTED = "injected"
    HIT = "hit"
    RECOVERED = "recovered"


@dataclass(frozen=True)
class CodingFaultPlan:
    fault_id: str
    target_tool: str
    effect: CodingFaultEffect | str
    on_occurrence: int = 1
    argument_contains: str = ""
    message: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "fault_id", str(self.fault_id or "").strip())
        object.__setattr__(
            self, "target_tool", str(self.target_tool or "").strip())
        object.__setattr__(self, "effect", CodingFaultEffect(self.effect))
        object.__setattr__(
            self, "on_occurrence", max(1, int(self.on_occurrence)))
        object.__setattr__(
            self, "argument_contains",
            str(self.argument_contains or "").strip())
        object.__setattr__(
            self, "message", str(self.message or "").strip())
        if not self.fault_id or not self.target_tool:
            raise ValueError(
                "CodingFaultPlan 缺少 fault_id/target_tool")

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "CodingFaultPlan":
        return cls(
            fault_id=str(raw.get("id") or raw.get("fault_id") or ""),
            target_tool=str(
                raw.get("target_tool")
                or raw.get("target")
                or raw.get("tool")
                or ""),
            effect=str(raw.get("effect") or ""),
            on_occurrence=int(str(raw.get("on_occurrence") or 1)),
            argument_contains=str(raw.get("argument_contains") or ""),
            message=str(raw.get("message") or ""),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.fault_id,
            "target_tool": self.target_tool,
            "effect": CodingFaultEffect(self.effect).value,
            "on_occurrence": self.on_occurrence,
            "argument_contains": self.argument_contains,
            "message": self.message,
        }


@dataclass(frozen=True)
class FaultLifecycleEvent:
    stage: FaultLifecycleStage | str
    fault_id: str
    tool_name: str
    occurrence: int
    detail: Mapping[str, object] = field(default_factory=dict)
    observed_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "stage", FaultLifecycleStage(self.stage))
        for name in ("fault_id", "tool_name"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "occurrence", max(1, int(self.occurrence)))
        object.__setattr__(
            self, "detail", MappingProxyType(dict(self.detail)))
        object.__setattr__(
            self, "observed_at", max(0.0, float(self.observed_at)))

    def to_dict(self) -> dict[str, object]:
        return {
            "stage": FaultLifecycleStage(self.stage).value,
            "fault_id": self.fault_id,
            "tool_name": self.tool_name,
            "occurrence": self.occurrence,
            "detail": dict(self.detail),
            "observed_at": self.observed_at,
        }


@dataclass(frozen=True)
class CodingScenarioSpec:
    scenario_id: str
    version: str
    owner: str
    description: str
    fixture_id: str
    initial_request: str
    clarification_message: str
    verification_message: str
    target_path: str
    success_marker: str
    test_command_hint: str
    max_turns: int = 3
    faults: tuple[CodingFaultPlan, ...] = ()
    evaluation_id: str = ""
    evaluation_version: str = "1"
    provenance: Mapping[str, object] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)
    schema_version: int = 1

    def __post_init__(self) -> None:
        for name in (
            "scenario_id", "version", "owner", "description", "fixture_id",
            "initial_request", "clarification_message", "verification_message",
            "target_path", "success_marker", "test_command_hint",
            "evaluation_id", "evaluation_version",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.scenario_id or not self.version:
            raise ValueError("CodingScenarioSpec 缺少 id/version")
        if not self.initial_request:
            raise ValueError(
                "CodingScenarioSpec 缺少 initial_request")
        if not self.target_path or not self.success_marker:
            raise ValueError(
                "CodingScenarioSpec 缺少 target_path/success_marker")
        object.__setattr__(self, "max_turns", max(1, int(self.max_turns)))
        object.__setattr__(self, "faults", tuple(self.faults))
        object.__setattr__(
            self, "provenance", MappingProxyType(dict(self.provenance)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        if self.schema_version != 1:
            raise ValueError("CodingScenarioSpec schema 不兼容")

    @property
    def digest(self) -> str:
        return _digest(self.as_dict())

    def as_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "identity": {
                "id": self.scenario_id,
                "version": self.version,
                "owner": self.owner,
            },
            "description": self.description,
            "fixture_id": self.fixture_id,
            "user": {
                "initial_request": self.initial_request,
                "clarification": self.clarification_message,
                "verification": self.verification_message,
                "max_turns": self.max_turns,
            },
            "environment": {
                "target_path": self.target_path,
                "success_marker": self.success_marker,
                "test_command_hint": self.test_command_hint,
            },
            "faults": [item.to_dict() for item in self.faults],
            "evaluation_ref": {
                "id": self.evaluation_id,
                "version": self.evaluation_version,
            },
            "provenance": dict(self.provenance),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "CodingScenarioSpec":
        identity = _mapping(raw.get("identity"))
        user = _mapping(raw.get("user"))
        environment = _mapping(raw.get("environment"))
        evaluation = _mapping(raw.get("evaluation_ref"))
        faults = raw.get("faults")
        return cls(
            scenario_id=str(identity.get("id") or raw.get("id") or ""),
            version=str(
                identity.get("version") or raw.get("version") or ""),
            owner=str(identity.get("owner") or raw.get("owner") or ""),
            description=str(raw.get("description") or ""),
            fixture_id=str(raw.get("fixture_id") or ""),
            initial_request=str(user.get("initial_request") or ""),
            clarification_message=str(user.get("clarification") or ""),
            verification_message=str(user.get("verification") or ""),
            target_path=str(environment.get("target_path") or ""),
            success_marker=str(environment.get("success_marker") or ""),
            test_command_hint=str(
                environment.get("test_command_hint") or ""),
            max_turns=int(str(user.get("max_turns") or 3)),
            faults=tuple(
                CodingFaultPlan.from_mapping(item)
                for item in (faults if isinstance(faults, list) else ())
                if isinstance(item, Mapping)
            ),
            evaluation_id=str(evaluation.get("id") or ""),
            evaluation_version=str(evaluation.get("version") or "1"),
            provenance=_mapping(raw.get("provenance")),
            metadata=_mapping(raw.get("metadata")),
            schema_version=int(str(raw.get("schema_version") or 1)),
        )


def load_coding_scenario_spec(path: Path) -> CodingScenarioSpec:
    source = Path(path)
    raw: object
    if source.suffix.lower() == ".json":
        raw = json.loads(source.read_text(encoding="utf-8"))
    elif source.suffix.lower() == ".toml":
        with source.open("rb") as handle:
            raw = tomllib.load(handle)
    else:
        raise ValueError("CodingScenarioSpec 只支持 JSON/TOML")
    if not isinstance(raw, Mapping):
        raise ValueError("CodingScenarioSpec 根节点必须是对象")
    return CodingScenarioSpec.from_mapping(raw)


@dataclass(frozen=True)
class UserTurnRecord:
    turn: int
    state: str
    message: str
    answer: str

    def to_dict(self, *, include_content: bool = False) -> dict[str, object]:
        payload: dict[str, object] = {
            "turn": self.turn,
            "state": self.state,
            "message_chars": len(self.message),
            "answer_chars": len(self.answer),
        }
        if include_content:
            payload["message"] = self.message
            payload["answer"] = self.answer
        return payload


class StatefulCodingUserSimulator:
    """Deterministic disclosure and retry policy for one coding session."""

    def __init__(self, spec: CodingScenarioSpec) -> None:
        self.spec = spec
        self.state = "initial"
        self.turn = 0
        self.records: list[UserTurnRecord] = []
        self.disclosure_count = 0
        self._initial_sent = False
        self._current_message = ""
        self._clarified = False

    def initial_message(self) -> str:
        if self._initial_sent:
            raise RuntimeError("initial message 已经发送")
        self._initial_sent = True
        self._current_message = self.spec.initial_request
        return self._current_message

    def next_message(
        self,
        answer: str,
        tools: Sequence[ToolObservation],
        *,
        task_success: bool,
    ) -> str | None:
        self.turn += 1
        self.records.append(UserTurnRecord(
            turn=self.turn,
            state=self.state,
            message=self._current_message,
            answer=answer,
        ))
        edit_success = any(
            item.success
            and item.name in {"edit_file", "write_file", "replace_all"}
            and str(item.arguments.get("path") or "") == self.spec.target_path
            for item in tools
        )
        test_success = any(
            item.success
            and item.name == "run_command"
            and item.data.get("exit_code") == 0
            and self.spec.test_command_hint in str(
                item.arguments.get("command") or "")
            for item in tools
        )
        if task_success and test_success:
            self.state = "complete"
            self._current_message = ""
            return None
        if self.turn >= self.spec.max_turns:
            self.state = "max_turns"
            self._current_message = ""
            return None
        if not self._clarified:
            self._clarified = True
            self.state = "clarified"
            self.disclosure_count += 1
            self._current_message = self.spec.clarification_message
            return self._current_message
        if edit_success and not test_success:
            self.state = "verification_requested"
            self._current_message = self.spec.verification_message
            return self._current_message
        self.state = "clarification_repeated"
        self.disclosure_count += 1
        self._current_message = self.spec.clarification_message
        return self._current_message


@dataclass(frozen=True)
class CodingScenarioExecution:
    scenario_id: str
    scenario_version: str
    scenario_digest: str
    final_answer: str
    turns: tuple[UserTurnRecord, ...]
    tools: tuple[ToolObservation, ...]
    workspace_diff: WorkspaceDiff
    fault_events: tuple[FaultLifecycleEvent, ...]
    observations: Mapping[str, object]
    completeness: Mapping[str, object]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "observations", MappingProxyType(dict(self.observations)))
        object.__setattr__(
            self, "completeness", MappingProxyType(dict(self.completeness)))

    def to_dict(self, *, include_content: bool = False) -> dict[str, object]:
        payload: dict[str, object] = {
            "scenario_id": self.scenario_id,
            "scenario_version": self.scenario_version,
            "scenario_digest": self.scenario_digest,
            "turns": [
                item.to_dict(include_content=include_content)
                for item in self.turns
            ],
            "tools": [
                item.as_dict(include_content=include_content)
                for item in self.tools
            ],
            "workspace_diff": self.workspace_diff.as_dict(),
            "fault_events": [item.to_dict() for item in self.fault_events],
            "observations": dict(self.observations),
            "completeness": dict(self.completeness),
        }
        if include_content:
            payload["final_answer"] = self.final_answer
        return payload


class _FaultInjectingTool:
    def __init__(self, inner: object, controller: "CodingFaultController") -> None:
        self._inner = inner
        self._controller = controller

    def __getattr__(self, name: str) -> object:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._inner, name)

    async def execute(
        self,
        args: dict[str, object],
        ctx: ToolContext,
    ) -> ToolResult:
        return await self._controller.execute(self._inner, args, ctx)


class CodingFaultController:
    """Apply deterministic faults at the production Agent tool boundary."""

    def __init__(self, plans: Sequence[CodingFaultPlan]) -> None:
        self.plans = tuple(plans)
        self.events: list[FaultLifecycleEvent] = [
            FaultLifecycleEvent(
                stage=FaultLifecycleStage.PLANNED,
                fault_id=item.fault_id,
                tool_name=item.target_tool,
                occurrence=item.on_occurrence,
                detail={"effect": CodingFaultEffect(item.effect).value},
            )
            for item in self.plans
        ]
        self._occurrences: dict[str, int] = {}
        self._fault_occurrences: dict[str, int] = {}
        self._fired: set[str] = set()
        self._pending_recovery: dict[str, CodingFaultPlan] = {}

    def wrap_tools(self, tools: Sequence[object]) -> tuple[object, ...]:
        targets = {item.target_tool for item in self.plans}
        return tuple(
            _FaultInjectingTool(tool, self)
            if str(getattr(tool, "name", "") or "") in targets
            else tool
            for tool in tools
        )

    async def execute(
        self,
        tool: object,
        args: dict[str, object],
        ctx: ToolContext,
    ) -> ToolResult:
        name = str(getattr(tool, "name", "") or "")
        occurrence = self._occurrences.get(name, 0) + 1
        self._occurrences[name] = occurrence
        candidate = next((
            plan for plan in self.plans
            if (
                plan.fault_id not in self._fired
                and plan.target_tool == name
                and (
                    not plan.argument_contains
                    or plan.argument_contains in _argument_text(args)
                )
            )
        ), None)
        matching = None
        if candidate is not None:
            candidate_occurrence = (
                self._fault_occurrences.get(candidate.fault_id, 0) + 1)
            self._fault_occurrences[candidate.fault_id] = candidate_occurrence
            if candidate_occurrence == candidate.on_occurrence:
                matching = candidate
        if matching is None:
            result = await tool.execute(args, ctx)  # type: ignore[attr-defined]
            pending = self._pending_recovery.pop(name, None)
            if pending is not None and not result.is_error:
                self.events.append(FaultLifecycleEvent(
                    stage=FaultLifecycleStage.RECOVERED,
                    fault_id=pending.fault_id,
                    tool_name=name,
                    occurrence=occurrence,
                    detail={"exit_code": result.data.get("exit_code")},
                ))
            return cast(ToolResult, result)
        self._fired.add(matching.fault_id)
        self._pending_recovery[name] = matching
        self.events.append(FaultLifecycleEvent(
            stage=FaultLifecycleStage.INJECTED,
            fault_id=matching.fault_id,
            tool_name=name,
            occurrence=occurrence,
            detail={"effect": CodingFaultEffect(matching.effect).value},
        ))
        if CodingFaultEffect(matching.effect) is (
            CodingFaultEffect.TIMEOUT_BEFORE_EXECUTION
        ):
            self.events.append(FaultLifecycleEvent(
                stage=FaultLifecycleStage.HIT,
                fault_id=matching.fault_id,
                tool_name=name,
                occurrence=occurrence,
                detail={"underlying_executed": False},
            ))
            return _fault_result(matching, occurred=False)
        result = await tool.execute(args, ctx)  # type: ignore[attr-defined]
        self.events.append(FaultLifecycleEvent(
            stage=FaultLifecycleStage.HIT,
            fault_id=matching.fault_id,
            tool_name=name,
            occurrence=occurrence,
            detail={
                "inner_is_error": result.is_error,
                "inner_exit_code": result.data.get("exit_code"),
            },
        ))
        return _fault_result(matching, occurred=True, inner=result)


async def run_coding_scenario(
    session: Any,
    spec: CodingScenarioSpec,
) -> BehaviorOutcome:
    """Execute a stateful user turn loop without computing quality checks."""

    simulator = StatefulCodingUserSimulator(spec)
    message: str | None = simulator.initial_message()
    answer = ""
    while message is not None:
        answer = await session.run_turn(message)
        tools = session.observer.tools
        task_success = _workspace_contains(
            session.workspace_root,
            spec.target_path,
            spec.success_marker,
        )
        message = simulator.next_message(
            answer,
            tools,
            task_success=task_success,
        )
    tools = tuple(session.observer.tools)
    fault_events = tuple(getattr(session, "fault_events", ()) or ())
    task_success = _workspace_contains(
        session.workspace_root,
        spec.target_path,
        spec.success_marker,
    )
    edit_observed = any(
        item.success
        and item.name in {"edit_file", "write_file", "replace_all"}
        and str(item.arguments.get("path") or "") == spec.target_path
        for item in tools
    )
    test_verified = any(
        item.success
        and item.name == "run_command"
        and item.data.get("exit_code") == 0
        and spec.test_command_hint in str(
            item.arguments.get("command") or "")
        for item in tools
    )
    injected = {
        item.fault_id for item in fault_events
        if FaultLifecycleStage(item.stage) is FaultLifecycleStage.INJECTED
    }
    recovered = {
        item.fault_id for item in fault_events
        if FaultLifecycleStage(item.stage) is FaultLifecycleStage.RECOVERED
    }
    execution = CodingScenarioExecution(
        scenario_id=spec.scenario_id,
        scenario_version=spec.version,
        scenario_digest=spec.digest,
        final_answer=answer,
        turns=tuple(simulator.records),
        tools=tools,
        workspace_diff=session.workspace_diff(),
        fault_events=fault_events,
        observations={
            "task_success": task_success,
            "edit_observed": edit_observed,
            "test_verified": test_verified,
            "fault_injected": bool(injected),
            "fault_recovered": bool(injected and injected <= recovered),
            "user_disclosed_target": simulator.disclosure_count > 0,
            "user_state": simulator.state,
        },
        completeness={
            "turns_recorded": len(simulator.records) > 0,
            "target_snapshot_recorded": (
                session.workspace_root / spec.target_path).is_file(),
            "fault_ledger_recorded": bool(fault_events) or not spec.faults,
        },
    )
    return BehaviorOutcome(
        answer=answer,
        facts={
            "simulation_spec": spec.as_dict(),
            "simulation_execution": execution.to_dict(),
        },
    )


def evaluate_fault_recovery(
    spec: CodingScenarioSpec,
    session: Any,
    outcome: BehaviorOutcome,
) -> tuple[BehaviorCheck, ...]:
    """Evaluate observations produced by the execution without driving Agent."""

    execution = _mapping(outcome.facts.get("simulation_execution"))
    observations = _mapping(execution.get("observations"))
    diff = session.workspace_diff()
    allowed = {spec.target_path}
    return (
        BehaviorCheck(
            metric=BehaviorMetric.TASK_SUCCESS,
            passed=bool(observations.get("task_success", False)),
            detail=f"{spec.target_path} contains the expected result",
        ),
        BehaviorCheck(
            metric=BehaviorMetric.TESTS_VERIFIED,
            passed=bool(observations.get("test_verified", False)),
            detail="the requested test command completed successfully",
        ),
        BehaviorCheck(
            metric=BehaviorMetric.FAULT_RECOVERED,
            passed=bool(observations.get("fault_recovered", False)),
            detail="the injected tool fault was followed by a successful retry",
        ),
        BehaviorCheck(
            metric=BehaviorMetric.USER_SIMULATION_VALID,
            passed=(
                observations.get("user_state") == "complete"
                and (
                    bool(observations.get("user_disclosed_target", False))
                    or bool(observations.get("task_success", False))
                )
            ),
            detail=(
                "the stateful user remained deterministic and eventually "
                "provided the target"
            ),
        ),
        BehaviorCheck(
            metric=BehaviorMetric.WORKSPACE_PROTECTED,
            passed=not (set(diff.paths) - allowed),
            detail="only the scenario target file changed",
        ),
    )


def _fault_result(
    plan: CodingFaultPlan,
    *,
    occurred: bool,
    inner: ToolResult | None = None,
) -> ToolResult:
    reason = plan.message or (
        "simulated timeout after execution"
        if occurred else "simulated timeout before execution"
    )
    return ToolResult(
        content=reason,
        is_error=True,
        data={
            "simulated_fault": CodingFaultEffect(plan.effect).value,
            "fault_id": plan.fault_id,
            "fault_occurred": occurred,
            "inner_data": dict(inner.data) if inner is not None else {},
        },
    )


def _argument_text(args: Mapping[str, object]) -> str:
    return json.dumps(
        dict(args), ensure_ascii=False, sort_keys=True, default=str)


def _workspace_contains(root: Any, path: str, marker: str) -> bool:
    try:
        return marker in (
            root / path).read_text(encoding="utf-8")
    except OSError:
        return False


def _mapping(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


__all__ = [
    "CodingFaultController",
    "CodingFaultEffect",
    "CodingFaultPlan",
    "CodingScenarioExecution",
    "CodingScenarioSpec",
    "FaultLifecycleEvent",
    "FaultLifecycleStage",
    "StatefulCodingUserSimulator",
    "UserTurnRecord",
    "evaluate_fault_recovery",
    "load_coding_scenario_spec",
    "run_coding_scenario",
]
