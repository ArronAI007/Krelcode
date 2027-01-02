"""Detect stalled execution and turn it into an explicit recovery decision."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from enum import Enum
import re
import time
from typing import Mapping, Optional, Protocol, Sequence

from krelcode.contracts.loop import Observation, ObservationSource, ObservationStatus
from krelcode.contracts.plan_control import PlanControl
from krelcode.contracts.recovery import FailureClass, RecoveryDecision, RecoveryStrategy, Repairability
from krelcode.core.messages import Message


class RecoveryHostPort(Protocol):
    history: list[Message]
    _current_turn_id: str

    async def _record_observation(self, observation: Observation) -> None: ...




class StepBoundaryAction(str, Enum):
    CONTINUE = "continue"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    MAX_STEPS = "max_steps"


@dataclass(frozen=True)
class StepBoundaryDecision:
    action: StepBoundaryAction
    reason: str = ""
    checkpoint_trigger: str = ""
    detail: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "action", StepBoundaryAction(self.action))
        object.__setattr__(self, "reason", str(self.reason or ""))
        object.__setattr__(
            self, "checkpoint_trigger", str(self.checkpoint_trigger or ""))
        object.__setattr__(self, "detail", dict(self.detail or {}))


def evaluate_step_boundary(
    *,
    step: int,
    max_steps: int,
    cancelled: bool = False,
    action_only: bool = False,
    elapsed_seconds: float = 0.0,
    timeout_seconds: float | None = None,
) -> StepBoundaryDecision:
    """Single pre-step guard: cancellation, loop cap and wall-clock timeout."""
    if cancelled and not action_only:
        return StepBoundaryDecision(
            StepBoundaryAction.CANCELLED,
            reason="turn cancellation requested",
            checkpoint_trigger="cancelled",
        )
    if max_steps > 0 and step > max_steps:
        return StepBoundaryDecision(
            StepBoundaryAction.MAX_STEPS,
            reason=f"single turn reached {max_steps} model step limit",
            checkpoint_trigger="max_steps",
        )
    if (
        timeout_seconds is not None
        and timeout_seconds > 0
        and elapsed_seconds >= timeout_seconds
    ):
        return StepBoundaryDecision(
            StepBoundaryAction.TIMED_OUT,
            reason=(
                f"turn wall-clock timeout: {elapsed_seconds:.1f}s "
                f">= {timeout_seconds:.1f}s"),
            checkpoint_trigger="timeout",
            detail={
                "elapsed_seconds": elapsed_seconds,
                "timeout_seconds": timeout_seconds,
            },
        )
    return StepBoundaryDecision(
        StepBoundaryAction.CONTINUE,
        checkpoint_trigger="step_success",
    )


def step_boundary_for_host(
    host: object,
    *,
    step: int,
    max_steps: int,
) -> StepBoundaryDecision:
    signal = getattr(host, "_turn_abort_signal", None)
    cancelled = bool(
        signal is not None and getattr(signal, "is_cancelled", False))
    action_only = bool(
        signal is not None and getattr(signal, "action_only", False))
    ledger = getattr(host, "budget_ledger", None)
    elapsed = 0.0
    timeout: float | None = None
    if ledger is not None:
        started = float(getattr(ledger, "started_at", time.monotonic()))
        elapsed = max(0.0, time.monotonic() - started)
        budget = getattr(ledger, "budget", None)
        raw_timeout = getattr(budget, "timeout_seconds", None)
        if raw_timeout is not None:
            timeout = float(raw_timeout)
    return evaluate_step_boundary(
        step=step,
        max_steps=max_steps,
        cancelled=cancelled,
        action_only=action_only,
        elapsed_seconds=elapsed,
        timeout_seconds=timeout,
    )


async def save_progress_checkpoint(
    host: object,
    turn_id: str,
    trigger: str,
    *,
    include_workspace: bool | None = None,
) -> str:
    """Persist a context/working/plan progress checkpoint (fail-visible)."""
    coordinator = getattr(host, "context_checkpoint_coordinator", None)
    capture = getattr(coordinator, "capture_progress", None)
    if not callable(capture):
        return ""
    try:
        return str(await capture(
            phase=trigger,
            turn_id=turn_id,
            include_workspace=include_workspace,
        ) or "")
    except Exception as exc:
        emitter = getattr(host, "_emit", None)
        if callable(emitter):
            from krelcode.core.events import ErrorOccurred
            try:
                await emitter(ErrorOccurred(
                    f"progress checkpoint failed: {type(exc).__name__}: {exc}",
                    "checkpoint",
                ))
            except Exception:
                pass
        return ""


class ProgressMonitor:
    """Track repeated actions, stale plans and absence of new task facts."""

    def __init__(
        self,
        *,
        window: int = 8,
        repeated_error_threshold: int = 3,
        no_fact_threshold: int = 4,
        stagnant_plan_threshold: int = 4,
        max_replans: int = 1,
        output_similarity_threshold: float = 0.86,
        repeated_output_threshold: int = 2,
    ) -> None:
        self.window = max(2, int(window))
        self.repeated_error_threshold = max(
            2, int(repeated_error_threshold))
        self.no_fact_threshold = max(2, int(no_fact_threshold))
        self.stagnant_plan_threshold = max(
            2, int(stagnant_plan_threshold))
        self.max_replans = max(0, int(max_replans))
        self._seen_facts: set[str] = set()
        self._replans = 0
        self._empty_fact_steps = 0
        self._plan_signature: tuple[object, ...] = ()
        self._plan_unchanged_steps = 0
        self.output_similarity_threshold = max(
            0.5, min(1.0, float(output_similarity_threshold)))
        self.repeated_output_threshold = max(
            2, int(repeated_output_threshold))
        self._last_output_signature = ""
        self._similar_output_streak = 0

    def inspect(
        self,
        *,
        step: int,
        observations: Sequence[Observation],
        plan_control: Optional[PlanControl],
        abort_reason: str = "",
    ) -> Optional[RecoveryDecision]:
        recent = tuple(observations[-self.window:])
        facts = _new_fact_digests(recent, self._seen_facts)
        if facts:
            self._empty_fact_steps = 0
        else:
            self._empty_fact_steps += 1

        plan_signature = _plan_signature(plan_control)
        if plan_signature != self._plan_signature:
            self._plan_signature = plan_signature
            self._plan_unchanged_steps = 0
        elif plan_signature:
            self._plan_unchanged_steps += 1

        repeated = _repeated_error_signature(
            recent, self.repeated_error_threshold)
        stagnant_plan = (
            bool(plan_signature)
            and self._plan_unchanged_steps >= self.stagnant_plan_threshold
            and self._empty_fact_steps >= self.no_fact_threshold
        )
        no_facts = self._empty_fact_steps >= self.no_fact_threshold
        if not abort_reason and not repeated and not no_facts and not stagnant_plan:
            return None

        if repeated:
            failure = FailureClass.REPEATED_EXPLORATION
            reason = (
                "repeated failing action observed "
                f"{self.repeated_error_threshold} times: {repeated}"
            )
        elif stagnant_plan:
            failure = FailureClass.NO_PROGRESS
            reason = (
                "plan and workspace facts have not changed for "
                f"{self.stagnant_plan_threshold} steps"
            )
        else:
            failure = FailureClass.NO_PROGRESS
            reason = (
                "no new task fact was observed for "
                f"{self.no_fact_threshold} steps"
            )
        self._replans += 1
        allowed = self._replans <= self.max_replans
        return RecoveryDecision(
            failure_class=failure,
            strategy=(
                RecoveryStrategy.REPLAN
                if allowed else RecoveryStrategy.ESCALATE
            ),
            repairability=(
                Repairability.REPLAN
                if allowed else Repairability.USER_ACTION
            ),
            reason=abort_reason or reason,
            retryable=allowed,
            requires_replan=allowed,
            requires_user=not allowed,
            attempt=self._replans,
            evidence={
                "step": max(0, int(step)),
                "empty_fact_steps": self._empty_fact_steps,
                "plan_unchanged_steps": self._plan_unchanged_steps,
                "plan_revision": (
                    plan_control.revision.revision_id
                    if plan_control is not None else ""),
                "repeated_signature": repeated,
                "observation_ids": [item.observation_id for item in recent],
            },
        )

    def observe_assistant_output(
        self,
        *,
        step: int,
        text: str,
    ) -> Optional[RecoveryDecision]:
        """Detect consecutive semantically similar assistant outputs."""
        normalized = _normalize_output_text(text)
        if len(normalized) < 24:
            return None
        previous = self._last_output_signature
        similarity = (
            _output_similarity(previous, normalized) if previous else 0.0)
        if previous and similarity >= self.output_similarity_threshold:
            self._similar_output_streak += 1
        else:
            self._similar_output_streak = 1
        self._last_output_signature = normalized
        if self._similar_output_streak < self.repeated_output_threshold:
            return None
        self._replans += 1
        allowed = self._replans <= self.max_replans
        return RecoveryDecision(
            failure_class=FailureClass.REPEATED_EXPLORATION,
            strategy=(
                RecoveryStrategy.REPLAN
                if allowed else RecoveryStrategy.ESCALATE
            ),
            repairability=(
                Repairability.REPLAN
                if allowed else Repairability.USER_ACTION
            ),
            reason=(
                "consecutive assistant outputs are "
                f"{similarity:.2f} similar "
                f"({self._similar_output_streak} steps)"
            ),
            retryable=allowed,
            requires_replan=allowed,
            requires_user=not allowed,
            attempt=self._replans,
            evidence={
                "step": max(0, int(step)),
                "output_similarity": round(similarity, 4),
                "similar_output_streak": self._similar_output_streak,
                "output_similarity_threshold": self.output_similarity_threshold,
                "repeated_output_threshold": self.repeated_output_threshold,
                "output_chars": len(normalized),
            },
        )

    def reset_after_replan(self) -> None:
        self._empty_fact_steps = 0
        self._plan_unchanged_steps = 0
        self._last_output_signature = ""
        self._similar_output_streak = 0


async def record_recovery_decision(
    host: RecoveryHostPort,
    decision: RecoveryDecision,
) -> Observation:
    record = {
        **decision.to_dict(),
        "error_envelope": decision.to_error_envelope().to_dict(),
    }
    observation = Observation(
        observation_id=(
            f"obs-recovery-{host._current_turn_id}-{decision.attempt}"),
        turn_id=host._current_turn_id,
        source=ObservationSource.SYSTEM,
        kind="recovery.decision",
        status=ObservationStatus.ERROR,
        summary=decision.reason,
        data=record,
        trust="trusted",
    )
    await host._record_observation(observation)
    host.history.append(Message.user(
        "[Recovery Decision]\n"
        f"- failure: {record['failure_class']}\n"
        f"- strategy: {record['strategy']}\n"
        f"- reason: {decision.reason}\n"
        "Revise the plan from this evidence. Do not repeat the same action "
        "without explaining what changed. Prefer a smaller verifiable step."
    ))
    return observation



def _normalize_output_text(text: object) -> str:
    value = re.sub(r"\s+", " ", str(text or "").casefold()).strip()
    return value


def _output_similarity(left: str, right: str) -> float:
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    sequence = SequenceMatcher(
        None, left[:4_000], right[:4_000], autojunk=False).ratio()
    token_re = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]")
    left_tokens = set(token_re.findall(left[:4_000]))
    right_tokens = set(token_re.findall(right[:4_000]))
    union = left_tokens | right_tokens
    jaccard = len(left_tokens & right_tokens) / len(union) if union else 0.0
    return max(sequence, jaccard)

def _new_fact_digests(
    observations: Sequence[Observation],
    seen: set[str],
) -> tuple[str, ...]:
    discovered: list[str] = []
    for item in observations:
        if ObservationStatus(item.status) is ObservationStatus.ERROR:
            continue
        if item.kind in {"recovery.decision", "verification.gap"}:
            continue
        digest = _observation_digest(item)
        if digest in seen:
            continue
        seen.add(digest)
        discovered.append(digest)
    return tuple(discovered)


def _fact_signal(data: Mapping[str, object]) -> str:
    """强进展信号：路径/命令/退出码/产物/节点等，而不只是文本摘要。"""
    keys = (
        "tool_name", "path", "file_path", "command", "exit_code",
        "changed_paths", "artifact_ids", "workflow_node_id",
        "plan_revision",
    )
    parts = []
    for key in keys:
        value = data.get(key)
        if value in (None, "", [], ()):
            continue
        parts.append(f"{key}={value}")
    return "|".join(parts)


def _observation_digest(observation: Observation) -> str:
    data = observation.data
    return ":".join((
        observation.kind,
        str(data.get("content_hash") or ""),
        str(data.get("result_data") or ""),
        _fact_signal(data),
        observation.summary,
    ))


def _repeated_error_signature(
    observations: Sequence[Observation],
    threshold: int,
) -> str:
    signatures = [
        _error_signature(item)
        for item in observations
        if ObservationStatus(item.status) is ObservationStatus.ERROR
        and item.kind not in {"verification.l2", "fact.grounding"}
    ]
    if not signatures:
        return ""
    signature, count = Counter(signatures).most_common(1)[0]
    return signature if count >= threshold else ""


def _error_signature(observation: Observation) -> str:
    data = observation.data
    diagnostics = data.get("diagnostics")
    error_kind = (
        str(diagnostics.get("error_kind") or "")
        if isinstance(diagnostics, Mapping) else ""
    )
    return ":".join((
        observation.kind,
        error_kind,
        str(data.get("content_hash") or ""),
        observation.summary,
    ))


def _plan_signature(
    plan_control: Optional[PlanControl],
) -> tuple[object, ...]:
    if plan_control is None or not plan_control.nodes:
        return ()
    return (
        plan_control.revision.revision_id,
        tuple(item.id for item in plan_control.nodes),
        tuple(str(item.status) for item in plan_control.nodes),
        plan_control.completed_ids,
    )


def progress_monitor_from_config(
    config: object,
    *,
    max_replans_fallback: int = 1,
) -> ProgressMonitor:
    """从 [runtime] progress_* 配置构造 ProgressMonitor（缺省回落默认值）。"""
    values = config if isinstance(config, Mapping) else {}

    def _int(key: str, default: int) -> int:
        raw = values.get(key)
        if isinstance(raw, bool) or raw is None:
            return default
        try:
            return int(raw)
        except (TypeError, ValueError):
            return default

    max_replans_raw = values.get("progress_max_replans")
    max_replans = (
        _int("progress_max_replans", max_replans_fallback)
        if max_replans_raw is not None else max_replans_fallback
    )
    def _float(key: str, default: float) -> float:
        raw = values.get(key)
        if isinstance(raw, bool) or raw is None:
            return default
        try:
            return float(raw)
        except (TypeError, ValueError):
            return default

    return ProgressMonitor(
        window=_int("progress_window", 8),
        repeated_error_threshold=_int("progress_repeated_error_threshold", 3),
        no_fact_threshold=_int("progress_no_fact_threshold", 4),
        stagnant_plan_threshold=_int("progress_stagnant_plan_threshold", 4),
        max_replans=max_replans,
        output_similarity_threshold=_float(
            "progress_output_similarity_threshold", 0.86),
        repeated_output_threshold=_int("progress_repeated_output_threshold", 2),
    )


__all__ = [
    "ProgressMonitor",
    "RecoveryHostPort",
    "progress_monitor_from_config",
    "record_recovery_decision",
]
