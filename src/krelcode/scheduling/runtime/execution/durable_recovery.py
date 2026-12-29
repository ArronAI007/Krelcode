"""Durable task location and cross-replica takeover coordination."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field, replace
from typing import Awaitable, Callable, Mapping, Sequence

from krelcode.contracts.recovery_actions import (
    append_saga_log,
    new_saga,
    update_saga_status,
    update_saga_step,
)
from krelcode.contracts.recovery import (
    SagaInstance,
    SagaStatus,
    SagaStep,
    SagaStepStatus,
)

import time
from typing import Any, cast

from krelcode.contracts.durable_execution import DurableExecutionMetrics, DurableTaskLocation, TakeoverMode, TakeoverOutcome, TakeoverResult
from krelcode.contracts.execution_fence import ExecutionFenceAcquireMode
from krelcode.contracts.execution_fence import FenceConflictError
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.task_lifecycle import TaskEventCursor


class DurableTaskLocator:
    """Resolve the authoritative recovery location from StatePointer."""

    def __init__(
        self,
        runtime: Any,
        *,
        pointer_store: object | None = None,
        recovery_bundle_store: object | None = None,
        event_journal: object | None = None,
    ) -> None:
        self.runtime = runtime
        self.pointer_store = (
            pointer_store
            if pointer_store is not None
            else getattr(runtime, "state_pointer_store", None)
        )
        self.recovery_bundle_store = (
            recovery_bundle_store
            if recovery_bundle_store is not None
            else getattr(runtime, "recovery_bundle_store", None)
        )
        self.event_journal = (
            event_journal
            if event_journal is not None
            else getattr(runtime, "events", None)
        )

    def resolve(self, task_id: str) -> DurableTaskLocation:
        identifier = str(task_id or "").strip()
        if not identifier:
            raise ValueError("task_id 不能为空")
        pointer = self._pointer(identifier)
        state = self._state(identifier)
        if pointer is None and state is not None:
            update = getattr(self.runtime, "update_state_pointer", None)
            if callable(update):
                update(identifier)
                pointer = self._pointer(identifier)
        bundle = self._latest_bundle(identifier)
        state_cursor = getattr(
            state, "event_cursor", TaskEventCursor()) if state else (
                TaskEventCursor())
        pointer_cursor = TaskEventCursor(
            sequence=int(getattr(pointer, "event_cursor", 0) or 0),
            event_id=str(getattr(pointer, "event_id", "") or ""),
            digest=str(getattr(pointer, "event_digest", "") or ""),
        ) if pointer is not None else TaskEventCursor()
        expected_cursor = (
            pointer_cursor if pointer_cursor.sequence > 0 else state_cursor)
        if expected_cursor.sequence <= 0 and bundle is not None:
            expected_cursor = bundle.event_cursor
        issues: list[str] = []
        verify = getattr(self.event_journal, "verify", None)
        verified = (
            verify(
                identifier,
                expected_cursor=expected_cursor,
            )
            if callable(verify) else None
        )
        if verified is not None and not verified.valid:
            issues.append(verified.reason or "event journal is not trusted")
        pointer_error = ""
        pointer_check = getattr(
            self.runtime, "_pointer_reconciliation_error", None)
        if state is not None and callable(pointer_check):
            pointer_error = str(
                pointer_check(identifier, state, pointer) or "")
            if pointer_error:
                issues.append(pointer_error)
        checkpoint = (
            getattr(state, "checkpoint", None) if state is not None else None)
        state_generation = int(
            getattr(pointer, "state_sequence", 0) or 0)
        if state_generation <= 0 and state is not None:
            state_generation = int(getattr(state, "sequence", 0) or 0)
        location = DurableTaskLocation(
            task_id=identifier,
            state_location=(
                str(getattr(self.runtime, "state_path", "") or "")
                if state is not None else ""),
            state_generation=state_generation,
            event_cursor=expected_cursor,
            latest_checkpoint_id=str(
                getattr(pointer, "checkpoint_id", "")
                or getattr(checkpoint, "checkpoint_id", "")
                or ""),
            latest_bundle_id=(
                str(getattr(bundle, "bundle_id", "") or "")
                if bundle is not None else ""),
            workspace_id=str(
                getattr(pointer, "workspace_id", "")
                or getattr(state, "workspace_id", "")
                or ""),
            workspace_generation=int(
                getattr(pointer, "workspace_generation", 0)
                or getattr(state, "workspace_generation", 0)
                or 0),
            workspace_snapshot_id=str(
                getattr(pointer, "workspace_snapshot_id", "")
                or getattr(state, "workspace_snapshot_id", "")
                or ""),
            artifact_refs=tuple(
                getattr(pointer, "artifact_refs", ())
                or getattr(state, "artifact_refs", ())
                or ()),
            evidence_refs=tuple(
                getattr(pointer, "evidence_refs", ())
                or getattr(state, "evidence_refs", ())
                or ()),
            execution_epoch=int(
                getattr(pointer, "execution_epoch", 0)
                or getattr(state, "execution_epoch", 0)
                or 0),
            fence_token=str(
                getattr(pointer, "fence_token", "")
                or getattr(state, "fence_token", "")
                or ""),
            worker_id=str(
                getattr(pointer, "worker_id", "")
                or getattr(state, "worker_id", "")
                or ""),
            lease_id=str(
                getattr(pointer, "lease_id", "")
                or (
                    getattr(getattr(state, "lease", None), "lease_id", "")
                )
                or ""),
            state_available=state is not None,
            bundle_available=bundle is not None,
            trusted=(verified.valid if verified is not None else True)
            and not issues,
            issues=tuple(issues),
        )
        return location

    def _pointer(self, task_id: str) -> Any | None:
        get = getattr(self.pointer_store, "get", None)
        return get(task_id) if callable(get) else None

    def _state(self, task_id: str) -> Any | None:
        try:
            return self.runtime.inspect(task_id)
        except KeyError:
            return None

    def _latest_bundle(self, task_id: str) -> Any | None:
        latest = getattr(
            self.recovery_bundle_store, "latest_for_task", None)
        return latest(task_id) if callable(latest) else None


class DurableTaskTakeoverCoordinator:
    """Acquire execution ownership and resume from pointer/bundle state."""

    def __init__(
        self,
        runtime: Any,
        *,
        locator: DurableTaskLocator | None = None,
        metrics_store: object | None = None,
        owner_id: str = "",
    ) -> None:
        self.runtime = runtime
        self.locator = locator or DurableTaskLocator(runtime)
        self.metrics_store = metrics_store
        self.owner_id = str(
            owner_id or getattr(runtime, "owner", "") or "takeover")

    async def takeover(
        self,
        task_id: str,
        executor: RuntimeTaskExecutorPort,
        *,
        mode: TakeoverMode | str,
        reason: str = "",
    ) -> TakeoverResult:
        started = time.perf_counter()
        resolved_mode = TakeoverMode(mode)
        location = self.locator.resolve(task_id)
        metrics_kwargs: dict[str, object] = {
            "takeover_attempted": True,
            "lease_expirations": (
                1 if resolved_mode is TakeoverMode.EXPIRED_LEASE else 0),
            "recovery_bundle_fallbacks": (
                1 if not location.state_available
                and location.bundle_available else 0),
        }
        if not location.recoverable:
            return self._result(
                task_id,
                resolved_mode,
                (
                    TakeoverOutcome.BLOCKED
                    if location.state_available or location.bundle_available
                    else TakeoverOutcome.NO_TASK
                ),
                started,
                reason=(
                    "; ".join(location.issues)
                    or "no trusted state or recovery bundle"
                ),
                location=location,
                metrics_kwargs=metrics_kwargs,
            )
        fence_store = getattr(self.runtime, "fence_store", None)
        acquire = getattr(fence_store, "acquire", None)
        if not callable(acquire):
            return self._result(
                task_id,
                resolved_mode,
                TakeoverOutcome.FAILED,
                started,
                reason="execution fence store unavailable",
                location=location,
                metrics_kwargs=metrics_kwargs,
            )
        fence = None
        try:
            fence = acquire(
                task_id=task_id,
                workspace_id=location.workspace_id,
                owner_id=self.owner_id,
                lease_id=f"lease-{self.owner_id}-{time.time_ns()}",
                ttl_seconds=float(
                    getattr(self.runtime, "lease_seconds", 3600.0)),
                mode=self._fence_mode(resolved_mode),
                expected_execution_epoch=location.execution_epoch,
                expected_owner_id=location.worker_id,
                reason=reason or resolved_mode.value,
            )
            if location.state_available:
                await self.runtime.recover(
                    task_id, executor, fence=fence)
                resumed_from = "state"
            else:
                await self.runtime.recover_from_bundle(
                    location.latest_bundle_id,
                    executor,
                    fence=fence,
                )
                resumed_from = "recovery_bundle"
            replayed = self._replayed_events(location)
            metrics_kwargs["replayed_event_count"] = replayed
            return self._result(
                task_id,
                resolved_mode,
                TakeoverOutcome.SUCCESS,
                started,
                reason="takeover resumed recovered task",
                location=location,
                resumed_from=resumed_from,
                fence_epoch=fence.execution_epoch,
                fence_token=fence.fence_token,
                metrics_kwargs=metrics_kwargs,
            )
        except FenceConflictError as exc:
            metrics_kwargs["stale_fence_rejections"] = 1
            return self._result(
                task_id,
                resolved_mode,
                TakeoverOutcome.CONFLICT,
                started,
                reason=str(exc),
                location=location,
                metrics_kwargs=metrics_kwargs,
            )
        except Exception as exc:
            decision = getattr(exc, "decision", None)
            checks = tuple(
                item.to_dict()
                for item in getattr(decision, "checks", ())
                if hasattr(item, "to_dict")
            )
            probe_failed = any(
                str(item.get("code") or "") in {
                    "execution_probe",
                    "runtime.event_state_integrity",
                }
                for item in checks
            )
            side_effect_blocked = any(
                str(item.get("code") or "").startswith("side_effects")
                for item in checks
            )
            if probe_failed:
                metrics_kwargs["recovery_probe_failures"] = 1
            if side_effect_blocked:
                metrics_kwargs["unknown_side_effect_blocks"] = 1
            if (
                "execution_fence_violation" in str(exc)
                or "current execution epoch changed" in str(exc)
            ):
                metrics_kwargs["stale_fence_rejections"] = 1
            if "state_cas_conflict" in str(exc):
                metrics_kwargs["state_cas_conflicts"] = 1
            if decision is None and location.state_available:
                mark_waiting_storage = getattr(
                    self.runtime, "_mark_waiting_storage", None)
                if callable(mark_waiting_storage):
                    try:
                        mark_waiting_storage(
                            task_id,
                            f"takeover failed: {type(exc).__name__}: {exc}",
                        )
                    except Exception:
                        pass
            return self._result(
                task_id,
                resolved_mode,
                (
                    TakeoverOutcome.BLOCKED
                    if decision is not None else TakeoverOutcome.FAILED
                ),
                started,
                reason=f"{type(exc).__name__}: {exc}",
                location=location,
                checks=checks,
                metrics_kwargs=metrics_kwargs,
            )

    def _result(
        self,
        task_id: str,
        mode: TakeoverMode,
        outcome: TakeoverOutcome,
        started: float,
        *,
        reason: str,
        location: DurableTaskLocation,
        resumed_from: str = "",
        fence_epoch: int = 0,
        fence_token: str = "",
        checks: tuple[dict[str, object], ...] = (),
        metrics_kwargs: dict[str, object] | None = None,
    ) -> TakeoverResult:
        duration_ms = (time.perf_counter() - started) * 1000.0
        result = TakeoverResult(
            task_id=task_id,
            mode=mode,
            outcome=outcome,
            decision_allowed=outcome is TakeoverOutcome.SUCCESS,
            resumed_from=resumed_from,
            execution_epoch=fence_epoch,
            fence_token=fence_token,
            replayed_events=int(str(
                (metrics_kwargs or {}).get("replayed_event_count", 0))),
            duration_ms=duration_ms,
            reason=reason,
            checks=checks,
            location=location,
        )
        record = getattr(self.metrics_store, "record", None)
        values = metrics_kwargs or {}
        if callable(record):
            record(DurableExecutionMetrics(
                task_id=task_id,
                takeover_succeeded=outcome is TakeoverOutcome.SUCCESS,
                takeover_duration_ms=duration_ms,
                takeover_attempted=bool(values.get(
                    "takeover_attempted", True)),
                stale_fence_rejections=int(str(values.get(
                    "stale_fence_rejections", 0))),
                lease_expirations=int(str(values.get(
                    "lease_expirations", 0))),
                replayed_event_count=int(str(values.get(
                    "replayed_event_count", 0))),
                recovery_bundle_fallbacks=int(str(values.get(
                    "recovery_bundle_fallbacks", 0))),
                recovery_probe_failures=int(str(values.get(
                    "recovery_probe_failures", 0))),
                unknown_side_effect_blocks=int(str(values.get(
                    "unknown_side_effect_blocks", 0))),
                state_cas_conflicts=int(str(values.get(
                    "state_cas_conflicts", 0))),
                metadata={
                    "mode": mode.value,
                    "outcome": outcome.value,
                    "reason": reason,
                    **values,
                },
            ))
        trace = getattr(self.runtime, "_trace_runtime_event", None)
        if callable(trace):
            trace(task_id, "durable_task_takeover", result.to_dict())
        return result

    def _replayed_events(self, location: DurableTaskLocation) -> int:
        bundle = self.locator._latest_bundle(location.task_id)
        if bundle is None:
            return 0
        return max(
            0,
            location.event_cursor.sequence
            - int(bundle.event_cursor.sequence),
        )

    def _fence_mode(
        self,
        mode: TakeoverMode,
    ) -> ExecutionFenceAcquireMode:
        return {
            TakeoverMode.EXPIRED_LEASE:
                ExecutionFenceAcquireMode.TAKEOVER_EXPIRED,
            TakeoverMode.HANDOFF: ExecutionFenceAcquireMode.HANDOFF,
            TakeoverMode.UPGRADE: ExecutionFenceAcquireMode.HANDOFF,
            TakeoverMode.FORCE_PREEMPT:
                ExecutionFenceAcquireMode.FORCE_PREEMPT,
        }[mode]


__all__ = ["DurableTaskLocator", "DurableTaskTakeoverCoordinator"]

@dataclass(frozen=True)
class SagaStepHandler:
    """Runtime callbacks for one Saga step (not persisted in contracts)."""

    step_id: str
    name: str = ""
    execute: Callable[[], Awaitable[object]] | None = None
    compensate: Callable[[SagaStep], Awaitable[object]] | None = None
    max_attempts: int = 1
    compensation_max_attempts: int = 1
    metadata: Mapping[str, object] = field(default_factory=dict)


class SagaCoordinator:
    """Orchestrated Saga with persisted log, retries, resume and compensation."""

    def __init__(
        self,
        store: object,
        *,
        clock: Callable[[], float] | None = None,
        auto_compensate: bool = True,
    ) -> None:
        self.store: Any = store
        self._clock = clock or time.time
        self.auto_compensate = bool(auto_compensate)

    def get(self, saga_id: str) -> SagaInstance | None:
        return cast(SagaInstance | None, self.store.load(saga_id))

    def pending(self) -> tuple[SagaInstance, ...]:
        lister = getattr(self.store, "list_pending", None)
        return tuple(lister()) if callable(lister) else ()

    def _save(self, saga: SagaInstance) -> SagaInstance:
        self.store.save(saga)
        return saga

    def _record(
        self,
        saga: SagaInstance,
        event_type: str,
        *,
        step_id: str = "",
        details: Mapping[str, object] | None = None,
    ) -> SagaInstance:
        return self._save(append_saga_log(
            saga,
            event_type,
            step_id=step_id,
            details=details,
            timestamp=float(self._clock()),
        ))

    @staticmethod
    def _result_digest(value: object) -> str:
        try:
            encoded = json.dumps(
                value,
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
        except (TypeError, ValueError):
            encoded = str(value)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    async def run(
        self,
        saga_id: str,
        handlers: Sequence[SagaStepHandler],
        *,
        task_id: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> SagaInstance:
        by_id = {handler.step_id: handler for handler in handlers}
        saga = cast(SagaInstance | None, self.store.load(saga_id))
        if saga is None:
            specs = [
                SagaStep(
                    step_id=handler.step_id,
                    name=handler.name or handler.step_id,
                    max_attempts=max(1, int(handler.max_attempts)),
                    compensation_max_attempts=max(
                        1, int(handler.compensation_max_attempts)),
                    metadata=handler.metadata,
                )
                for handler in handlers
            ]
            saga = self._save(new_saga(
                saga_id,
                specs,
                task_id=task_id,
                metadata=metadata or {},
                created_at=float(self._clock()),
            ))
            saga = self._record(saga, "saga_created")
        elif saga.terminal:
            return saga
        else:
            saga = self._record(saga, "saga_resumed")
        if saga.status is SagaStatus.COMPENSATING:
            return await self._compensate(saga, by_id)
        if saga.status is SagaStatus.CREATED:
            saga = self._save(update_saga_status(saga, SagaStatus.RUNNING))
            saga = self._record(saga, "saga_started")
        for index, step in enumerate(saga.steps):
            if SagaStepStatus(step.status) in {
                SagaStepStatus.COMPLETED, SagaStepStatus.SKIPPED,
            }:
                continue
            handler = by_id.get(step.step_id)
            if handler is None or handler.execute is None:
                return await self._fail(
                    saga,
                    by_id,
                    step.step_id,
                    f"no execute handler for saga step {step.step_id}",
                )
            if saga.current_step_index != index:
                saga = self._save(replace(saga, current_step_index=index))
            saga, ok = await self._run_forward_step(saga, handler)
            if not ok:
                failed_step = saga.step(step.step_id)
                return await self._fail(
                    saga, by_id, step.step_id,
                    str(failed_step.error if failed_step is not None else ""))
        saga = self._save(update_saga_status(
            saga, SagaStatus.COMPLETED, current_step_index=len(saga.steps)))
        return self._record(saga, "saga_completed")

    async def _run_forward_step(
        self,
        saga: SagaInstance,
        handler: SagaStepHandler,
    ) -> tuple[SagaInstance, bool]:
        step = saga.step(handler.step_id)
        assert step is not None
        max_attempts = max(1, int(handler.max_attempts))
        first_attempt = step.attempts + 1
        for attempt in range(first_attempt, max_attempts + 1):
            saga = self._save(update_saga_step(
                saga,
                handler.step_id,
                status=SagaStepStatus.RUNNING,
                attempts=attempt,
                error="",
            ))
            saga = self._record(
                saga, "step_started", step_id=handler.step_id,
                details={"attempt": attempt})
            try:
                assert handler.execute is not None
                result = await handler.execute()
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                if attempt < max_attempts:
                    saga = self._save(update_saga_step(
                        saga, handler.step_id,
                        status=SagaStepStatus.RUNNING,
                        attempts=attempt, error=error))
                    saga = self._record(
                        saga, "step_retry_scheduled",
                        step_id=handler.step_id,
                        details={"attempt": attempt, "error": error})
                    continue
                saga = self._save(update_saga_step(
                    saga, handler.step_id,
                    status=SagaStepStatus.FAILED,
                    attempts=attempt, error=error))
                saga = self._record(
                    saga, "step_failed", step_id=handler.step_id,
                    details={"attempt": attempt, "error": error})
                return saga, False
            digest = self._result_digest(result)
            saga = self._save(update_saga_step(
                saga, handler.step_id,
                status=SagaStepStatus.COMPLETED,
                attempts=attempt, error="", result_digest=digest))
            saga = self._record(
                saga, "step_completed", step_id=handler.step_id,
                details={"attempt": attempt, "result_digest": digest})
            return saga, True
        error = step.error or "max attempts exhausted"
        saga = self._save(update_saga_step(
            saga, handler.step_id,
            status=SagaStepStatus.FAILED, error=error))
        return saga, False

    async def _fail(
        self,
        saga: SagaInstance,
        handlers: Mapping[str, SagaStepHandler],
        step_id: str,
        error: str,
    ) -> SagaInstance:
        if not self.auto_compensate:
            saga = self._save(update_saga_status(
                saga, SagaStatus.FAILED, error=error))
            return self._record(
                saga, "saga_failed", step_id=step_id,
                details={"error": error})
        saga = self._save(update_saga_status(
            saga, SagaStatus.COMPENSATING, error=error))
        saga = self._record(
            saga, "saga_compensating", step_id=step_id,
            details={"error": error})
        return await self._compensate(saga, handlers)

    async def _compensate(
        self,
        saga: SagaInstance,
        handlers: Mapping[str, SagaStepHandler],
    ) -> SagaInstance:
        failed = False
        for step in reversed(saga.steps):
            if SagaStepStatus(step.status) is not SagaStepStatus.COMPLETED:
                continue
            handler = handlers.get(step.step_id)
            if handler is None or handler.compensate is None:
                saga = self._save(update_saga_step(
                    saga, step.step_id,
                    status=SagaStepStatus.COMPENSATION_FAILED,
                    error="no compensation handler",
                ))
                saga = self._record(
                    saga, "compensation_failed", step_id=step.step_id,
                    details={"error": "no compensation handler"})
                failed = True
                continue
            max_attempts = max(1, int(handler.compensation_max_attempts))
            succeeded = False
            for attempt in range(
                step.compensation_attempts + 1, max_attempts + 1,
            ):
                saga = self._save(update_saga_step(
                    saga, step.step_id,
                    status=SagaStepStatus.COMPENSATING,
                    compensation_attempts=attempt,
                    error="",
                ))
                saga = self._record(
                    saga, "compensation_started", step_id=step.step_id,
                    details={"attempt": attempt})
                try:
                    await handler.compensate(step)
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
                    if attempt < max_attempts:
                        saga = self._record(
                            saga, "compensation_retry_scheduled",
                            step_id=step.step_id,
                            details={"attempt": attempt, "error": error})
                        continue
                    saga = self._save(update_saga_step(
                        saga, step.step_id,
                        status=SagaStepStatus.COMPENSATION_FAILED,
                        compensation_attempts=attempt, error=error))
                    saga = self._record(
                        saga, "compensation_failed", step_id=step.step_id,
                        details={"attempt": attempt, "error": error})
                    failed = True
                else:
                    saga = self._save(update_saga_step(
                        saga, step.step_id,
                        status=SagaStepStatus.COMPENSATED,
                        compensation_attempts=attempt, error=""))
                    saga = self._record(
                        saga, "compensation_completed", step_id=step.step_id,
                        details={"attempt": attempt})
                    succeeded = True
                    break
            if not succeeded and not failed:
                failed = True
        status = (
            SagaStatus.COMPENSATION_FAILED if failed
            else SagaStatus.COMPENSATED
        )
        saga = self._save(update_saga_status(
            saga, status, error=saga.error if failed else ""))
        return self._record(
            saga,
            "saga_compensation_failed" if failed else "saga_compensated",
            details={"compensated_steps": [
                step.step_id for step in saga.steps
                if SagaStepStatus(step.status) is SagaStepStatus.COMPENSATED
            ]},
        )

    async def resume(
        self,
        saga_id: str,
        handlers: Sequence[SagaStepHandler],
    ) -> SagaInstance:
        return await self.run(saga_id, handlers)

    async def cancel(
        self,
        saga_id: str,
        handlers: Sequence[SagaStepHandler],
        *,
        reason: str = "saga cancelled",
    ) -> SagaInstance:
        saga = cast(SagaInstance | None, self.store.load(saga_id))
        if saga is None:
            raise KeyError(f"未知 Saga: {saga_id}")
        if saga.terminal:
            return saga
        by_id = {handler.step_id: handler for handler in handlers}
        if not saga.completed_step_ids:
            saga = self._save(update_saga_status(
                saga, SagaStatus.CANCELLED, error=reason))
            return self._record(
                saga, "saga_cancelled", details={"reason": reason})
        saga = self._save(update_saga_status(
            saga, SagaStatus.COMPENSATING, error=reason))
        saga = self._record(
            saga, "saga_compensating", details={"reason": reason})
        return await self._compensate(saga, by_id)


__all__ = [
    "SagaCoordinator",
    "SagaStepHandler",
]
