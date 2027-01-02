"""Explicit five-stage Agent Loop runner."""
from __future__ import annotations
import asyncio
import time
from dataclasses import replace
from typing import Awaitable, Callable
from typing import cast
from krelcode.contracts.acceptance import AcceptanceResult, AcceptanceStatus
from krelcode.contracts.agent import AgentContract
from krelcode.contracts.application import TaskBudget
from krelcode.contracts.loop import (
    LoopPhase,
    LoopTerminationReason,
    VerificationGap,
)
from krelcode.contracts.middleware import (
    ExtensionLifecyclePoint,
    MiddlewareAction,
    MiddlewareContext,
)
from krelcode.contracts.recovery import (
    FailureClass,
    RecoveryDecision,
    RecoveryStrategy,
)
from krelcode.contracts.budget import (
    BudgetAction,
    BudgetDimension,
    BudgetSnapshot,
    UnfinishedManifest,
)
from krelcode.core.events import (
    QueryPhaseChanged,
    ArtifactLifecycleChanged,
    ErrorClassified,
    ProgressUpdated,
    TaskStateChanged,
    RunCancelled,
    RunFailed,
    RunFinished,
    StepStarted,
    MiddlewareEvaluated,
    RecoveryDecided,
)
from krelcode.decision.llm.base import FINISH_LENGTH
from krelcode.decision.llm.error_policy import classify_llm_error
from ...context.recovery import recover_context
from ..assemble.acceptance import AcceptanceGateError, AcceptanceReviewRequired
from krelcode.contracts.acceptance import HumanReviewSignature
from ..assemble.contract_gate import contract_verification_gaps
from .cancel_budget import finish_cancel_turn, persist_terminal_checkpoint
from .confidence_gate import enforce_confidence_gates
from .loop_state import AgentLoopStateMachine
from .loop_control import filter_final_output
from ..model.model_turn import finish_reason_failure
from .verification_chain import maybe_run_l2_verification, run_step_fact_grounding
from .progress import (
    ProgressMonitor,
    StepBoundaryAction,
    progress_monitor_from_config,
    record_recovery_decision,
    save_progress_checkpoint,
    step_boundary_for_host,
)
from ..assemble.runtime_ports import LLMTurnResultPort, LoopRunnerHostPort
from ..assemble.budget_control import (
    BudgetControlHost,
    build_unfinished_manifest,
    handle_budget_gate,
    initialize_budget,
    partial_delivery_text,
    record_llm_budget,
)
def _failure_category(reason: LoopTerminationReason) -> str:
    if reason is LoopTerminationReason.POLICY_DENIED: return "policy"
    if reason is LoopTerminationReason.TIMED_OUT: return "timeout"
    if reason in {
        LoopTerminationReason.BUDGET_EXHAUSTED,
        LoopTerminationReason.PARTIAL_DELIVERY,
        LoopTerminationReason.MAX_STEPS,
    }:
        return "budget"
    if reason is LoopTerminationReason.PROTOCOL_ERROR: return "provider"
    if reason is LoopTerminationReason.NO_PROGRESS: return "no_progress"
    return "internal"

class _ExtensionTerminated(Exception):
    """Carries the final text when an extension short-circuits the turn.

    Every extension point used to repeat ``if terminal is not None: return
    terminal``; raising instead keeps each lifecycle point a single statement and
    makes "forgot to propagate the short circuit" unrepresentable.
    """

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text

class TurnLoopRunner:
    """Drive Prepare → Model → Act → Observe → Verify with explicit states."""

    def __init__(
        self,
        host: LoopRunnerHostPort,
        *,
        turn_id: str,
        max_steps: int,
        token_budget: int | None,
        budget_model: str = "",
    ) -> None:
        self.host = host
        self.turn_id = turn_id
        self.max_steps = max_steps
        self.token_budget = token_budget
        self.budget_model = budget_model
        self.state = AgentLoopStateMachine(turn_id, host._emit)
        config = getattr(host, "confidence_gate_config", None); enabled = bool(getattr(config, "enabled", False)) if config is not None else False
        setattr(host, "confidence_gate_preflight", (lambda tool_call: enforce_confidence_gates(
            self, ("model_response", "plan", "tool_selection", "tool_arguments"),
            step=self.state.step, tool_call=tool_call)) if enabled else None)
        self.progress = ProgressMonitor()
        self._overflow_retries = 0; self.last_cancel_residual = ""  # 收尾超预算时记录残留阶段

    async def run(self) -> str:
        """Drive the loop until a terminal state, returning the final text."""
        try:
            budget_host = await self._initialize()
            return await self._steps(budget_host)
        except _ExtensionTerminated as terminal:
            return terminal.text
        except asyncio.CancelledError:
            await self._cancel_turn()
            raise
        except Exception as exc:
            if self.state.phase is LoopPhase.FAILED:
                raise
            await self._fail(
                LoopTerminationReason.FAILED,
                f"{type(exc).__name__}: {exc}",
                source="loop",
                exception=exc,
            )
        raise AssertionError("Loop runner exhausted without terminal state")

    async def _initialize(self) -> BudgetControlHost:
        host = self.host
        await host._bind_loop_state_machine(self.state)
        host._failure_counts = {}
        host._token_total = 0
        self._overflow_retries = 0
        budget_host = cast(BudgetControlHost, host)
        request_budget = (
            host.application_request.budget
            if host.application_request is not None else TaskBudget())
        initialize_budget(
            budget_host,
            replace(
                request_budget,
                max_steps=self.max_steps,
                max_tokens=(
                    self.token_budget
                    if self.token_budget is not None
                    else request_budget.max_tokens
                ),
            ),
            model=self.budget_model,
        )
        services = getattr(host, "services", None)
        core = getattr(services, "core", None)
        self.progress = progress_monitor_from_config(
            getattr(core, "progress_config", None),
            max_replans_fallback=(host.agent_contract.max_recovery_attempts if host.agent_contract is not None else 1))
        return budget_host

    async def _steps(self, budget_host: BudgetControlHost) -> str:
        await self._extension(ExtensionLifecyclePoint.TASK_START)
        await self._extension(ExtensionLifecyclePoint.PREPARE_BEFORE)
        for step in range(1, self.max_steps + 1):
            boundary = step_boundary_for_host(
                self.host, step=step, max_steps=self.max_steps)
            if boundary.action is StepBoundaryAction.CANCELLED:
                raise asyncio.CancelledError(boundary.reason)
            if boundary.action is StepBoundaryAction.TIMED_OUT:
                await self._fail(
                    LoopTerminationReason.TIMED_OUT,
                    boundary.reason,
                    source="loop_boundary",
                )
            if boundary.action is StepBoundaryAction.MAX_STEPS:
                await self._fail(
                    LoopTerminationReason.MAX_STEPS,
                    boundary.reason,
                    source="max_steps",
                )
            terminal = await self._step(step, budget_host)
            if terminal is not None:
                return terminal
            await save_progress_checkpoint(
                self.host, self.turn_id, "step_success",
                include_workspace=False)
        return await self._exhausted(budget_host)

    async def _step(self, step: int, budget_host: BudgetControlHost) -> str | None:
        await self._step_prepare(step, budget_host)
        if not await enforce_confidence_gates(self, ("task_classification",), step=step): return None
        llm_turn = await self._step_model(step, budget_host)
        assistant = llm_turn.message
        fact_report = await run_step_fact_grounding(self.host, step=step, turn_id=self.turn_id, assistant_text=assistant.content or "")
        if fact_report.blocking: await self._fail(LoopTerminationReason.REVIEW_REQUIRED, fact_report.block_reason, source="fact_grounding"); return None
        await maybe_run_l2_verification(self.host, self, step=step, turn_id=self.turn_id, assistant=assistant, fact_report=fact_report)
        output_recovery = self.progress.observe_assistant_output(step=step, text=assistant.content or "") if assistant.content else None
        if output_recovery is not None: await self._handle_recovery(output_recovery)
        if not assistant.tool_calls:
            if not await enforce_confidence_gates(self, ("model_response", "plan"), step=step, llm_turn=llm_turn): return None
            return await self._verify(assistant.content or "")
        if not await enforce_confidence_gates(self, (), step=step): return None
        await self._step_act(step, llm_turn)
        return None
    async def _step_prepare(
        self,
        step: int,
        budget_host: BudgetControlHost,
    ) -> None:
        host = self.host
        await self.state.set_step(step); await host._emit(StepStarted(step))
        if host.step_gate is not None:
            await host.step_gate()
        await host._inject_steering()
        await self._step_budget_gate(budget_host)
    async def _step_budget_gate(self, budget_host: BudgetControlHost) -> None:
        snapshot = await handle_budget_gate(budget_host)
        if snapshot.action not in {
            BudgetAction.PARTIAL_DELIVERY,
            BudgetAction.STOP,
        }:
            return
        stopped = snapshot.action is BudgetAction.STOP
        pressure = getattr(
            budget_host, "resource_pressure_last_decision", None)
        pressure_reason = str(getattr(pressure, "reason", "") or "")
        pressure_stop = bool(
            pressure_reason
            and str(getattr(getattr(pressure, "action", ""), "value", ""))
            in {"partial_delivery", "fail_closed"}
        )
        hard_detail = "; ".join(
            f"{BudgetDimension(item.dimension).value} "
            f"{item.used:g}/{item.hard_limit:g}"
            for item in snapshot.dimensions
            if BudgetDimension(item.dimension).value
            in snapshot.hard_dimensions
            and item.hard_limit is not None
        )
        await self._budget_partial(
            snapshot,
            reason=(
                pressure_reason
                if pressure_stop
                else (
                    (
                        "user cancelled at budget threshold"
                        if budget_host.user_input_port is not None
                        else "hard budget exhausted"
                    )
                    if stopped
                    else (
                        "hard budget threshold reached"
                        if snapshot.hard_dimensions
                        else "user selected partial delivery at soft limit"
                    )
                )
            ),
            detail=hard_detail,
            termination_reason=(
                LoopTerminationReason.BUDGET_EXHAUSTED
                if stopped
                else LoopTerminationReason.PARTIAL_DELIVERY
            ),
        )
    async def _step_model(
        self,
        step: int,
        budget_host: BudgetControlHost,
    ) -> LLMTurnResultPort:
        host = self.host
        await self._extension(
            ExtensionLifecyclePoint.MODEL_BEFORE,
            metadata={"step": step},
        )
        await self._phase(
            LoopPhase.MODEL,
            f"模型判断下一步（Step {step}）",
        )
        try:
            llm_turn = await host._llm_turn(step)
        except Exception as exc:
            if not classify_llm_error(exc).requires_context_compression:
                raise
            llm_turn = await self._recover_overflow(
                step, budget_host, exc)
        if (
            llm_turn.finish_reason == FINISH_LENGTH
            and not llm_turn.message.tool_calls
        ):
            llm_turn = await self._recover_length(
                step, budget_host, llm_turn)
        if host.budget_ledger is not None:
            host.budget_ledger.record_step()
        await record_llm_budget(
            budget_host,
            dict(llm_turn.usage),
            total_tokens=host._token_total,
        )
        assistant = llm_turn.message
        await self._extension(
            ExtensionLifecyclePoint.MODEL_AFTER,
            metadata={
                "step": step,
                "finish_reason": llm_turn.finish_reason or "",
                "tool_call_count": len(assistant.tool_calls or ()),
            },
        )
        finish_failure = finish_reason_failure(
            llm_turn.finish_reason,
            has_tool_calls=bool(assistant.tool_calls),
        )
        if finish_failure is not None:
            if assistant.tool_calls:
                await host._apply_tool_results(
                    assistant.tool_calls, llm_turn.tool_results)
            await self._fail(
                LoopTerminationReason.PROTOCOL_ERROR,
                finish_failure,
                source="provider",
            )
        return llm_turn

    async def _recover_overflow(
        self,
        step: int,
        budget_host: BudgetControlHost,
        error: Exception,
    ) -> LLMTurnResultPort:
        """Compact and retry once when the provider reports context overflow."""
        if self._overflow_retries >= 1:
            raise error
        self._overflow_retries += 1
        host = self.host
        await recover_context(host, trigger="context_overflow")
        return await host._llm_turn(step)

    async def _recover_length(
        self,
        step: int,
        budget_host: BudgetControlHost,
        llm_turn: LLMTurnResultPort,
    ) -> LLMTurnResultPort:
        """Drop a truncated assistant message, compact, and retry once."""
        host = self.host
        # The model executor already appended the response.  Keeping it would
        # leave consecutive assistant messages and leak the half answer into
        # the retry context.
        if host.history and host.history[-1] is llm_turn.message:
            host.history.pop()
        await record_llm_budget(
            budget_host,
            dict(llm_turn.usage),
            total_tokens=host._token_total,
        )
        await recover_context(host, trigger="length_recovery")
        return await host._llm_turn(step)

    async def _step_act(
        self,
        step: int,
        llm_turn: LLMTurnResultPort,
    ) -> None:
        host = self.host; assistant = llm_turn.message
        await self._extension(
            ExtensionLifecyclePoint.ACTION_BEFORE,
            metadata={"tool_call_count": len(assistant.tool_calls or ())},
        )
        if self.state.phase is LoopPhase.MODEL:
            await self._phase(LoopPhase.ACT, "tool actions requested")
        tool_calls = assistant.tool_calls or []
        abort_reason = await host._apply_tool_results(
            tool_calls, llm_turn.tool_results)
        recovery = self.progress.inspect(
            step=step,
            observations=self.state.observations,
            plan_control=host._turn_tool_context.plan_control,
            abort_reason=abort_reason or "",
        )
        if recovery is not None:
            await self._handle_recovery(recovery)
        await self._step_observe(llm_turn, abort_reason)

    async def _step_observe(
        self,
        llm_turn: LLMTurnResultPort,
        abort_reason: str | None,
    ) -> None:
        assistant = llm_turn.message
        await self._extension(
            ExtensionLifecyclePoint.STATE_COMMIT,
            metadata={
                "tool_call_count": len(assistant.tool_calls or ()),
                "result_count": len(llm_turn.tool_results),
            },
        )
        await self._extension(
            ExtensionLifecyclePoint.ACTION_AFTER,
            metadata={"abort_reason": abort_reason or ""},
        )
        if self.state.phase is LoopPhase.ACT:
            await self._extension(ExtensionLifecyclePoint.OBSERVE_BEFORE)
            await self._phase(
                LoopPhase.OBSERVE,
                "tool observations collected",
            )
            await self._extension(ExtensionLifecyclePoint.OBSERVE_AFTER)
        await self._phase(
            LoopPhase.PREPARE,
            "observations applied; rebuilding task view",
        )
        await self._extension(ExtensionLifecyclePoint.PREPARE_AFTER)

    async def _exhausted(self, budget_host: BudgetControlHost) -> str:
        ledger = self.host.budget_ledger
        reason = f"单轮达到 {self.max_steps} 个模型步骤上限"
        if ledger is not None:
            await self._budget_partial(
                ledger.snapshot(),
                reason=reason,
                detail=f"steps {self.max_steps}/{self.max_steps}",
                termination_reason=LoopTerminationReason.MAX_STEPS,
            )
        await self._fail(
            LoopTerminationReason.MAX_STEPS,
            reason,
            source="max_steps",
        )
        raise AssertionError("_fail must not return")

    async def _cancel_turn(self) -> None:
        self.last_cancel_residual = await finish_cancel_turn(self)

    async def _handle_recovery(self, decision: RecoveryDecision) -> None:
        await record_recovery_decision(self.host, decision)
        await self.host._emit(RecoveryDecided(
            failure_class=FailureClass(decision.failure_class).value,
            strategy=RecoveryStrategy(decision.strategy).value,
            reason=decision.reason,
            retryable=decision.retryable,
            requires_replan=decision.requires_replan,
            requires_user=decision.requires_user,
            attempt=decision.attempt,
            evidence=decision.evidence,
        ))
        if not decision.retryable:
            await self._fail(
                LoopTerminationReason.NO_PROGRESS,
                decision.reason,
                source="recovery",
            )
        self.progress.reset_after_replan()

    async def _verify(self, text: str) -> str | None:
        """Run acceptance for a candidate answer.

        Returns the final text when the turn completes, ``None`` when the loop
        should keep working (retryable gap), and raises through ``_fail`` when
        the turn cannot continue.
        """
        host = self.host
        state = self.state
        await self._extension(
            ExtensionLifecyclePoint.VERIFY_BEFORE,
            metadata={"candidate_text": text[:2_000]},
        )
        attempt = await state.begin_verification(
            "model requested completion; running acceptance")
        result = await host._evaluate_acceptance(text)
        host.acceptance_result = result
        await self._publish_evidence(result)
        await self._extension(
            ExtensionLifecyclePoint.VERIFY_AFTER,
            metadata={
                "attempt": attempt,
                "acceptance_passed": bool(result is not None and result.passed),
                "acceptance_status": (
                    result.status.value if result is not None else ""),
            },
        )
        contract = host.agent_contract
        if result is None or result.passed or contract is None:
            return await self._complete(text)
        gaps = contract_verification_gaps(result)
        if self._retryable(result, contract, gaps, attempt):
            await host._record_verification_gaps(gaps, attempt)
            await self._phase(
                LoopPhase.PREPARE,
                f"verification gap {attempt}; returning to Prepare",
            )
            return None
        if result.status is AcceptanceStatus.NEEDS_REVIEW:
            answered = await self._apply_human_review(text, result)
            if answered is not None:
                return answered
            await self._fail(
                LoopTerminationReason.REVIEW_REQUIRED,
                f"验收需要人工复核: {result.reason}",
                source="acceptance",
                exception=AcceptanceReviewRequired(result),
            )
        await self._fail(
            LoopTerminationReason.ACCEPTANCE_FAILED,
            f"验收未通过: {result.reason}",
            source="acceptance",
            exception=AcceptanceGateError(result),
        )
        return None

    async def _publish_evidence(self, result: AcceptanceResult | None) -> None:
        if result is None:
            return
        for evidence in result.evidence:
            artifact = evidence.artifact
            if artifact is None:
                continue
            await self.host._emit(ArtifactLifecycleChanged(
                artifact_id=artifact.id,
                status="ready" if evidence.passed else "validating",
                kind=evidence.kind or "artifact",
                version=artifact.version,
                digest=artifact.digest,
                summary=evidence.summary,
                metadata={
                    "deliverable_id": evidence.deliverable_id,
                    "source": evidence.source,
                    "passed": evidence.passed,
                },
            ))

    def _retryable(
        self,
        result: AcceptanceResult,
        contract: AgentContract,
        gaps: tuple[VerificationGap, ...],
        attempt: int,
    ) -> bool:
        return (
            contract.enforce_acceptance
            and result.status is AcceptanceStatus.FAILED
            and attempt < contract.max_verification_attempts
            and all(gap.retryable for gap in gaps)
        )

    @property
    def task_id(self) -> str:
        return self.host.current_task_id or self.turn_id

    async def _finish_completed(self, text: str, *, reason: str) -> str:
        """Emit the one canonical success terminal sequence."""
        host = self.host
        text = await filter_final_output(host, text)
        await persist_terminal_checkpoint(host, self.turn_id, "end")
        await self.state.complete(text)
        await host._emit(TaskStateChanged(
            task_id=self.task_id, state="completed", previous_state="running",
            reason=reason, turn_id=self.turn_id,
        ))
        await host._emit(RunFinished(text, turn_id=self.turn_id))
        return text

    async def _complete(self, text: str) -> str:
        await self._extension(
            ExtensionLifecyclePoint.TASK_COMPLETE,
            metadata={"candidate_text": text[:2_000]},
        )
        return await self._finish_completed(
            text, reason="task verification passed")

    async def _apply_human_review(
        self,
        text: str,
        result: AcceptanceResult,
    ) -> str | None:
        """Let the operator approve a NEEDS_REVIEW verdict; ``None`` when not."""
        host = self.host
        answer = await host.request_user_input(
            "任务已完成但验收需要人工确认。是否批准完成？",
            ("approve", "reject"),
            allow_free_text=False,
        )
        if answer is None or answer.casefold() not in {
            "approve", "approved", "yes", "y", "批准", "通过",
        }:
            return None
        principal = getattr(
            getattr(host, "tool_context", None), "principal", None)
        approver_id = str(
            getattr(principal, "subject", "") or "interactive-user")
        signature = HumanReviewSignature.from_result(
            result,
            approver_id=approver_id,
            metadata={"source": "interactive-review"},
        )
        host.acceptance_result = replace(
            result,
            status=AcceptanceStatus.PASSED,
            reason="human review approved",
            human_review=signature,
            metadata={
                **dict(result.metadata),
                "human_review": "approved",
                "human_review_signature": signature.to_dict(),
            },
        )
        await self._extension(
            ExtensionLifecyclePoint.TASK_COMPLETE,
            metadata={
                "candidate_text": text[:2_000],
                "human_review": "approved",
            },
        )
        return await self._finish_completed(
            text, reason="human review approved")

    async def _phase(self, phase: LoopPhase, reason: str) -> None:
        transition = await self.state.transition(
            phase,
            reason,
            step=self.state.step,
        )
        await self.host._emit(QueryPhaseChanged(
            phase.value,
            reason,
        ))
        plan = self.host._turn_tool_context.plan_control
        total = len(plan.nodes) if plan is not None else 0
        completed = (
            len(plan.completed_ids) if plan is not None else 0)
        await self.host._emit(ProgressUpdated(
            stage=phase.value,
            milestone=phase.value,
            message=reason,
            completed=completed,
            total=total,
            percent=(
                round(completed * 100.0 / total, 2)
                if total else None
            ),
            step=self.state.step,
        ))
        _ = transition

    async def _extension(
        self,
        point: ExtensionLifecyclePoint,
        *,
        metadata: dict[str, object] | None = None,
        enforce: bool = True,
    ) -> None:
        host = self.host
        pipeline = host.middleware_pipeline
        if pipeline is None:
            return
        application = host.application_request
        plan_control = host._turn_tool_context.plan_control
        budget = host.budget_ledger
        context = MiddlewareContext(
            turn_id=self.turn_id,
            phase=self.state.phase.value,
            step=self.state.step,
            lifecycle_point=point,
            goal=application.goal if application is not None else "",
            permission_mode=(
                host._turn_tool_context.runtime.permission_mode.value),
            plan=(
                plan_control.as_dict()
                if plan_control is not None else {}),
            budget=(
                budget.snapshot().as_record()
                if budget is not None else {}),
            observation_ids=tuple(
                item.observation_id for item in self.state.observations),
            metadata=metadata or {},
        )
        result = await pipeline.evaluate(point, context)
        applied = await host._apply_middleware_result(result)
        if result.evaluations or applied:
            await host._emit(MiddlewareEvaluated(
                lifecycle_point=point.value,
                action=result.action.value,
                reason=result.reason,
                evaluations=tuple(
                    item.to_dict() for item in result.evaluations),
                applied_patches=tuple(
                    patch.to_dict() for patch in applied),
            ))
        if not enforce:
            return
        if result.action is MiddlewareAction.DENY:
            await self._fail(
                LoopTerminationReason.POLICY_DENIED,
                result.reason or f"middleware denied at {point.value}",
                source="middleware",
            )
        if result.action is MiddlewareAction.SHORT_CIRCUIT:
            text = result.short_circuit_text
            if self.state.phase is not LoopPhase.VERIFY:
                await self._phase(
                    LoopPhase.VERIFY,
                    f"middleware short-circuit at {point.value}",
                )
            await self._finish_completed(
                text, reason=f"middleware short-circuit at {point.value}")
            raise _ExtensionTerminated(text)

    async def _fail(
        self,
        reason: LoopTerminationReason,
        error: str,
        *,
        source: str,
        exception: BaseException | None = None,
        unfinished: UnfinishedManifest | None = None,
    ) -> None:
        phase = (
            "partial" if reason is LoopTerminationReason.PARTIAL_DELIVERY
            else "failed")
        await persist_terminal_checkpoint(self.host, self.turn_id, phase)
        await self._extension(
            ExtensionLifecyclePoint.TASK_FAIL,
            metadata={"source": source, "error": error[:2_000]},
            enforce=False,
        )
        await self.host._record_turn_error(error, source)
        terminated = await self.state.fail(
            reason,
            error,
            metadata={"source": source},
            unfinished=unfinished,
        )
        category = _failure_category(reason)
        partial = reason is LoopTerminationReason.PARTIAL_DELIVERY
        await self.host._emit(TaskStateChanged(
            task_id=self.task_id,
            state="partial" if partial else "failed",
            previous_state="running", reason=error, turn_id=self.turn_id,
            metadata={"partial": partial, "termination": reason.value},
        ))
        await self.host._emit(ErrorClassified(
            category=category,
            code=reason.value,
            message=error,
            source=source,
            retryable=False,
            requires_user=category in {"policy", "budget"},
            recovery_options=(
                ("adjust_policy", "escalate")
                if category == "policy"
                else ("extend_budget", "deliver_partial")
                if category == "budget"
                else ("retry", "replan", "escalate")
            ),
        ))
        await self.host._emit(RunFailed(
            reason=reason.value,
            termination=reason.value,
            turn_id=self.turn_id,
            detail=error,
            unfinished=(
                unfinished.as_record() if unfinished is not None else {}),
        ))
        raise (exception or terminated)

    async def _budget_partial(
        self,
        snapshot: BudgetSnapshot,
        *,
        reason: str,
        detail: str,
        termination_reason: LoopTerminationReason,
    ) -> None:
        host = self.host
        manifest = build_unfinished_manifest(
            cast(BudgetControlHost, host),
            snapshot,
            reason=reason + (f": {detail}" if detail else ""),
        )
        await self._fail(
            termination_reason,
            partial_delivery_text(manifest),
            source="budget",
            unfinished=manifest,
        )

__all__ = ["TurnLoopRunner"]
