"""Controlled production-trace reconstruction and differential reporting."""

from __future__ import annotations

from krelcode.core.layout import WorkspaceLayout
import json
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from pathlib import Path
from typing import Mapping, Optional, Sequence

from krelcode.contracts.change_admission import ChangeCandidate, EvaluationReport
from krelcode.contracts.evaluation import BehaviorFixture, EvaluationHarnessPort


class ReplayMode(str, Enum):
    CONTROLLED_RECONSTRUCTION = "controlled_reconstruction"


REPLAY_LIMITATIONS = (
    "captured content is not a complete task snapshot",
    "external services and production side effects are not replayed",
    "missing events, filesystem state and dependency versions can change results",
    "unknown or irreversible side effects block replay unless explicitly overridden",
    "equivalence with the original execution is not claimed",
)


@dataclass(frozen=True)
class ReplaySafetyAssessment:
    replay_safe: bool = True
    blocked_side_effects: tuple[str, ...] = ()
    unknown_side_effects: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "replay_safe": self.replay_safe,
            "blocked_side_effects": list(self.blocked_side_effects),
            "unknown_side_effects": list(self.unknown_side_effects),
            "reasons": list(self.reasons),
        }


def assess_replay_safety(trace: "ReplayTrace") -> ReplaySafetyAssessment:
    """Fail-closed replay safety check over captured side-effect facts."""
    blocked: list[str] = []
    unknown: list[str] = []
    reasons: list[str] = []
    for event in trace.events:
        name = str(event.get("name") or "")
        payload = event.get("payload")
        payload_map = payload if isinstance(payload, Mapping) else {}
        if name == "side_effect_confirmation_required":
            effect_id = str(
                payload_map.get("effect_id")
                or payload_map.get("tool_call_id")
                or "unknown")
            status = str(payload_map.get("status") or "unknown")
            blocked.append(effect_id)
            if status in {"unknown", "pending", "compensation_failed"}:
                unknown.append(effect_id)
            reasons.append(
                f"side effect confirmation required: {effect_id} ({status})")
        side_effect_status = str(
            payload_map.get("side_effect_status") or "").strip()
        if side_effect_status in {
            "committed", "unknown", "pending", "compensation_failed",
        }:
            effect_id = str(
                payload_map.get("effect_id")
                or payload_map.get("action_id")
                or name or "unknown")
            blocked.append(effect_id)
            if side_effect_status != "committed":
                unknown.append(effect_id)
            reasons.append(
                f"{name} side effect status={side_effect_status}")
        if name == "tool_call_completed":
            execution = payload_map.get("execution")
            if isinstance(execution, Mapping):
                status = str(
                    execution.get("side_effect_status") or "").strip()
                if status in {
                    "committed", "unknown", "pending", "compensation_failed",
                }:
                    effect_id = str(
                        execution.get("effect_id")
                        or payload_map.get("action_id")
                        or "unknown")
                    blocked.append(effect_id)
                    if status != "committed":
                        unknown.append(effect_id)
                    reasons.append(
                        f"tool side effect status={status}")
    blocked = sorted(set(blocked))
    unknown = sorted(set(unknown))
    return ReplaySafetyAssessment(
        replay_safe=not blocked and not unknown,
        blocked_side_effects=tuple(blocked),
        unknown_side_effects=tuple(unknown),
        reasons=tuple(reasons),
    )
@dataclass(frozen=True)
class ReplayTrace:
    trace_id: str
    run_id: str
    task: str
    events: tuple[Mapping[str, object], ...]
    application: Mapping[str, object] = field(default_factory=dict)
    release_id: str = ""
    model: str = ""
    original: Mapping[str, object] = field(default_factory=dict)

    @classmethod
    def from_events(
        cls,
        events: Sequence[object],
        *,
        manifest: Optional[Mapping[str, object]] = None,
    ) -> "ReplayTrace":
        values = tuple(_event_mapping(event) for event in events)
        run_started = next((
            event for event in values if event.get("name") == "run_started"
        ), None)
        if run_started is None:
            raise ValueError("Trace 缺少 run_started")
        trace_id = next(
            (str(event.get("trace_id") or "")
             for event in values if event.get("trace_id")), "")
        payload = run_started.get("payload")
        payload_map = payload if isinstance(payload, Mapping) else {}
        application = payload_map.get("application")
        task = str(payload_map.get("input") or "")
        release = (
            manifest.get("runtime_release")
            if isinstance(manifest, Mapping) else None
        )
        release_id = ""
        if isinstance(release, Mapping):
            release_id = str(release.get("release_id") or "")
        return cls(
            trace_id=trace_id,
            run_id=str(run_started.get("run_id") or ""),
            task=task,
            events=values,
            application=(
                dict(application) if isinstance(application, Mapping) else {}),
            release_id=release_id,
            model=str(
                manifest.get("model") if isinstance(manifest, Mapping) else ""
            ),
            original=trace_metrics(values),
        )

    def safety(self) -> ReplaySafetyAssessment:
        return assess_replay_safety(self)

    def fixture(self, *, workspace: str = "") -> BehaviorFixture:
        safety = self.safety()
        return BehaviorFixture(
            fixture_id=f"trace:{self.trace_id or self.run_id}",
            task=self.task,
            workspace=workspace,
            expected={
                "source_trace_id": self.trace_id,
                "source_release_id": self.release_id,
            },
            metadata={
                "application": dict(self.application),
                "source_model": self.model,
                "reconstruction_mode": (
                    ReplayMode.CONTROLLED_RECONSTRUCTION.value),
                "equivalence_claimed": False,
                "replay_safe": safety.replay_safe,
                "replay_safety": safety.to_dict(),
            },
        )


@dataclass(frozen=True)
class TraceReplayReport:
    trace_id: str
    fixture_id: str
    evaluated: bool
    passed: bool
    original: Mapping[str, object]
    replayed: Mapping[str, object] = field(default_factory=dict)
    delta: Mapping[str, object] = field(default_factory=dict)
    evaluation: Optional[EvaluationReport] = None
    error: str = ""
    mode: ReplayMode | str = ReplayMode.CONTROLLED_RECONSTRUCTION
    equivalence_claimed: bool = False
    limitations: tuple[str, ...] = REPLAY_LIMITATIONS
    replay_safety: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", ReplayMode(self.mode))
        object.__setattr__(
            self, "equivalence_claimed", bool(self.equivalence_claimed))
        object.__setattr__(self, "limitations", tuple(self.limitations))
        object.__setattr__(
            self, "replay_safety", MappingProxyType(dict(self.replay_safety)))

    def to_dict(self) -> dict[str, object]:
        return {
            "trace_id": self.trace_id,
            "fixture_id": self.fixture_id,
            "evaluated": self.evaluated,
            "passed": self.passed,
            "original": dict(self.original),
            "replayed": dict(self.replayed),
            "delta": dict(self.delta),
            "evaluation": (
                {
                    "passed": self.evaluation.passed,
                    "score": self.evaluation.score,
                    "checks": [
                        {
                            "name": check.name,
                            "passed": check.passed,
                            "reason": check.reason,
                        }
                        for check in self.evaluation.checks
                    ],
                }
                if self.evaluation is not None else None
            ),
            "error": self.error,
            "mode": ReplayMode(self.mode).value,
            "equivalence_claimed": self.equivalence_claimed,
            "limitations": list(self.limitations),
            "replay_safety": dict(self.replay_safety),
        }


class ProductionTraceReplayAdapter:
    """Reconstruct a controlled fixture from captured production evidence."""

    def __init__(
        self,
        *,
        harness: Optional[EvaluationHarnessPort] = None,
        candidate: Optional[ChangeCandidate] = None,
        allow_unsafe_replay: bool = False,
    ) -> None:
        self.harness = harness
        self.candidate = candidate
        self.allow_unsafe_replay = bool(allow_unsafe_replay)

    async def replay(
        self,
        trace: Mapping[str, object],
        fixture: BehaviorFixture,
    ) -> Mapping[str, object]:
        replay_trace = _trace_from_mapping(trace)
        report = await self.replay_trace(
            replay_trace,
            fixture=fixture,
        )
        return report.to_dict()

    async def replay_trace(
        self,
        trace: ReplayTrace,
        *,
        fixture: Optional[BehaviorFixture] = None,
        allow_unsafe_replay: Optional[bool] = None,
    ) -> TraceReplayReport:
        selected = fixture or trace.fixture()
        safety = trace.safety()
        allowed = (
            self.allow_unsafe_replay
            if allow_unsafe_replay is None else bool(allow_unsafe_replay)
        )
        if not safety.replay_safe and not allowed:
            return TraceReplayReport(
                trace_id=trace.trace_id,
                fixture_id=selected.fixture_id,
                evaluated=False,
                passed=False,
                original=trace.original,
                error=(
                    "replay blocked by side-effect safety gate: "
                    + "; ".join(safety.reasons)
                ),
                replay_safety=safety.to_dict(),
            )
        if self.harness is None or self.candidate is None:
            return TraceReplayReport(
                trace_id=trace.trace_id,
                fixture_id=selected.fixture_id,
                evaluated=False,
                passed=False,
                original=trace.original,
                error="replay harness/candidate 未配置",
                replay_safety=safety.to_dict(),
            )
        try:
            evaluation = await self.harness.evaluate(
                selected, self.candidate)
        except Exception as exc:
            return TraceReplayReport(
                trace_id=trace.trace_id,
                fixture_id=selected.fixture_id,
                evaluated=True,
                passed=False,
                original=trace.original,
                error=f"{type(exc).__name__}: {exc}",
                replay_safety=safety.to_dict(),
            )
        replayed = _report_metrics(evaluation)
        delta = _metrics_delta(trace.original, replayed)
        return TraceReplayReport(
            trace_id=trace.trace_id,
            fixture_id=selected.fixture_id,
            evaluated=True,
            passed=evaluation.passed,
            original=trace.original,
            replayed=replayed,
            delta=delta,
            evaluation=evaluation,
            replay_safety=safety.to_dict(),
        )


def load_replay_trace(
    workspace_root: Path,
    run_id: str,
) -> ReplayTrace:
    root = Path(workspace_root).expanduser().resolve()
    run_dir = _layout(root).observability_runs / run_id
    events = _read_jsonl(run_dir / "events.jsonl")
    manifest = _read_json(run_dir / "manifest.json")
    return ReplayTrace.from_events(events, manifest=manifest)


def trace_metrics(events: Sequence[object]) -> Mapping[str, object]:
    tools = 0
    artifacts: set[str] = set()
    errors = 0
    cost = 0.0
    input_tokens = 0
    output_tokens = 0
    for raw_event in events:
        event = _event_mapping(raw_event)
        name = str(event.get("name") or "")
        kind = str(event.get("kind") or "")
        payload = event.get("payload")
        payload_map = payload if isinstance(payload, Mapping) else {}
        if name == "tool_call_started":
            tools += 1
        elif name == "artifact_lifecycle_changed":
            artifact_id = str(payload_map.get("artifact_id") or "")
            if artifact_id:
                artifacts.add(artifact_id)
        elif kind == "error" or name == "run_failed":
            errors += 1
        usage = payload_map.get("usage")
        if isinstance(usage, Mapping):
            try:
                input_tokens += int(usage.get("input_tokens") or 0)
                output_tokens += int(usage.get("output_tokens") or 0)
                cost += float(usage.get("cost_usd") or 0.0)
            except (TypeError, ValueError):
                pass
    return {
        "tool_count": tools,
        "artifact_count": len(artifacts),
        "error_count": errors,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": cost,
    }


def _report_metrics(report: EvaluationReport) -> Mapping[str, object]:
    facts = report.metadata.get("facts")
    metadata = dict(facts) if isinstance(facts, Mapping) else {}
    return {
        "passed": report.passed,
        "score": report.score,
        **metadata,
    }


def _metrics_delta(
    original: Mapping[str, object],
    replayed: Mapping[str, object],
) -> Mapping[str, object]:
    keys = {
        *original,
        *replayed,
    }
    output: dict[str, object] = {}
    for key in keys:
        before = original.get(key)
        after = replayed.get(key)
        if isinstance(before, (int, float)) and isinstance(
            after, (int, float)
        ):
            output[key] = float(after) - float(before)
    return output


def _trace_from_mapping(raw: Mapping[str, object]) -> ReplayTrace:
    events_raw = raw.get("events")
    events = tuple(
        dict(item) for item in events_raw if isinstance(item, Mapping)
    ) if isinstance(events_raw, (list, tuple)) else ()
    manifest = raw.get("manifest")
    return ReplayTrace.from_events(
        events,
        manifest=manifest if isinstance(manifest, Mapping) else None,
    )


def _read_jsonl(path: Path) -> tuple[Mapping[str, object], ...]:
    if not path.is_file():
        raise FileNotFoundError(path)
    output = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        raw = json.loads(line)
        if isinstance(raw, Mapping):
            output.append(dict(raw))
    return tuple(output)


def _event_mapping(event: object) -> Mapping[str, object]:
    if isinstance(event, Mapping):
        return dict(event)
    to_dict = getattr(event, "to_dict", None)
    if callable(to_dict):
        value = to_dict()
        if isinstance(value, Mapping):
            return dict(value)
    raise TypeError("replay event 必须可投影为 object")


def _read_json(path: Path) -> Mapping[str, object]:
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    return raw if isinstance(raw, Mapping) else {}


__all__ = [
    "ProductionTraceReplayAdapter",
    "REPLAY_LIMITATIONS",
    "ReplaySafetyAssessment",
    "assess_replay_safety",
    "ReplayMode",
    "ReplayTrace",
    "TraceReplayReport",
    "load_replay_trace",
    "trace_metrics",
]


def _layout(root: Path) -> WorkspaceLayout:
    return WorkspaceLayout.for_workspace(root)
