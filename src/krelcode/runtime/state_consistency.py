"""Bounded cross-store commit coordination with compensation and invalidation."""

from __future__ import annotations

from typing import Callable, Mapping, Sequence

from ..contracts.durable_commit import (
    DurableCommitRecord,
    DurableCommitStatus,
    DurableCommitStorePort,
    new_transaction_id,
)
from krelcode.contracts.state_objects import CrossStoreCommitPlan
from krelcode.contracts.state_pointers import CrossStoreCommitResult


class CrossStoreCommitFailed(RuntimeError):
    def __init__(self, result: CrossStoreCommitResult) -> None:
        self.result = result
        super().__init__("cross-store commit failed: " + ", ".join(result.errors))


class LocalCrossStoreCommitCoordinator:
    def commit(
        self,
        plan: CrossStoreCommitPlan,
        *,
        atomic_operations: Mapping[str, Callable[[], object]],
        eventual_operations: Mapping[str, Callable[[], object]] | None = None,
        compensations: Mapping[str, Callable[[], object]] | None = None,
        invalidate: Callable[[str], object] | None = None,
    ) -> CrossStoreCommitResult:
        eventual = dict(eventual_operations or {})
        compensation_ops = dict(compensations or {})
        completed: list[str] = []
        errors: list[str] = []
        try:
            for component in plan.atomic_components:
                operation = atomic_operations.get(component)
                if operation is None:
                    raise KeyError(
                        f"缺少 Atomic Component 操作: {component}")
                operation()
                completed.append(component)
        except Exception as exc:
            errors.append(f"atomic: {type(exc).__name__}: {exc}")
            compensated = self._compensate(
                completed, compensation_ops, errors)
            return CrossStoreCommitResult(
                plan_id=plan.plan_id,
                committed=False,
                atomic_components=tuple(completed),
                compensated_components=compensated,
                errors=tuple(errors),
                metadata=dict(plan.metadata),
            )
        eventual_completed: list[str] = []
        stale: list[object] = []
        for component in plan.eventual_components:
            operation = eventual.get(component)
            if operation is None:
                errors.append(f"eventual: missing operation {component}")
                continue
            try:
                operation()
                eventual_completed.append(component)
            except Exception as exc:
                errors.append(
                    f"eventual: {component}: {type(exc).__name__}: {exc}")
        if invalidate is not None:
            for object_id in plan.derived_invalidation:
                try:
                    invalidate(object_id)
                    stale.append(object_id)
                except Exception as exc:
                    errors.append(
                        f"invalidate: {object_id}: "
                        f"{type(exc).__name__}: {exc}")
        return CrossStoreCommitResult(
            plan_id=plan.plan_id,
            committed=not errors,
            atomic_components=tuple(completed),
            eventual_components=tuple(eventual_completed),
            stale_objects=tuple(str(item) for item in stale),
            errors=tuple(errors),
            metadata={
                **dict(plan.metadata),
                "derived_invalidation": list(
                    plan.derived_invalidation),
            },
        )

    def _compensate(
        self,
        completed: list[str],
        compensations: Mapping[str, Callable[[], object]],
        errors: list[str],
    ) -> tuple[str, ...]:
        compensated: list[str] = []
        for component in reversed(completed):
            operation = compensations.get(component)
            if operation is None:
                continue
            try:
                operation()
                compensated.append(component)
            except Exception as exc:
                errors.append(
                    f"compensate: {component}: "
                    f"{type(exc).__name__}: {exc}")
        return tuple(compensated)


class DurableCrossStoreCommitCoordinator:
    """Journal-first commit coordinator with recoverable pending transactions."""

    def __init__(
        self,
        store: DurableCommitStorePort,
        *,
        owner: str = "local",
    ) -> None:
        self.store = store
        self.owner = str(owner or "local")

    def commit(
        self,
        plan: CrossStoreCommitPlan,
        *,
        atomic_operations: Mapping[str, Callable[[], object]],
        eventual_operations: Mapping[str, Callable[[], object]] | None = None,
        compensations: Mapping[str, Callable[[], object]] | None = None,
        invalidate: Callable[[str], object] | None = None,
        revision_readers: Mapping[str, Callable[[], str]] | None = None,
    ) -> CrossStoreCommitResult:
        transaction_id = new_transaction_id()
        record = DurableCommitRecord(
            transaction_id=transaction_id,
            plan_id=plan.plan_id,
            session_id=plan.session_id,
            task_ids=plan.task_ids,
            status=DurableCommitStatus.PREPARED,
            atomic_components=plan.atomic_components,
            eventual_components=plan.eventual_components,
            expected_revisions=plan.expected_revisions,
            component_manifests=plan.component_manifests,
            owner=self.owner,
            metadata={
                **dict(plan.metadata),
                "derived_invalidation": list(
                    plan.derived_invalidation),
            },
        )
        self.store.put(record)
        mismatch = self._revision_mismatch(record, revision_readers)
        if mismatch:
            record = record.advance(
                status=DurableCommitStatus.NEEDS_ATTENTION,
                errors=(mismatch,),
            )
            self.store.put(record)
            return self._result(record)
        return self._continue(
            record,
            atomic_operations=atomic_operations,
            eventual_operations=eventual_operations or {},
            compensations=compensations or {},
            invalidate=invalidate,
        )

    def recover_pending(
        self,
        *,
        record_filter: Callable[[DurableCommitRecord], bool] | None = None,
        atomic_operations: Mapping[str, Callable[[], object]] | None = None,
        atomic_operation_factory: (
            Callable[[DurableCommitRecord, str], Callable[[], object] | None]
            | None
        ) = None,
        eventual_operations: Mapping[str, Callable[[], object]] | None = None,
        compensations: Mapping[str, Callable[[], object]] | None = None,
        invalidate: Callable[[str], object] | None = None,
        revision_readers: Mapping[str, Callable[[], str]] | None = None,
    ) -> tuple[CrossStoreCommitResult, ...]:
        results: list[CrossStoreCommitResult] = []
        for record in self.store.list_pending():
            if record_filter is not None and not record_filter(record):
                continue
            mismatch = self._revision_mismatch(record, revision_readers)
            if mismatch:
                record = record.advance(
                    status=DurableCommitStatus.NEEDS_ATTENTION,
                    errors=(*record.errors, mismatch),
                )
                self.store.put(record)
                results.append(self._result(record))
                continue
            results.append(self._continue(
                record,
                atomic_operations=atomic_operations or {},
                atomic_operation_factory=atomic_operation_factory,
                eventual_operations=eventual_operations or {},
                compensations=compensations or {},
                invalidate=invalidate,
            ))
        return tuple(results)

    def abort(
        self,
        transaction_id: str,
        *,
        compensations: Mapping[str, Callable[[], object]],
        errors: Sequence[str] = (),
    ) -> CrossStoreCommitResult:
        record = self.store.get(transaction_id)
        if record is None:
            raise KeyError(transaction_id)
        failure_errors = list(record.errors)
        failure_errors.extend(str(item) for item in errors if str(item))
        compensated = self._compensate(
            list(record.completed_components),
            compensations,
            failure_errors,
        )
        status = (
            DurableCommitStatus.ABORTED
            if set(compensated) == set(record.completed_components)
            else DurableCommitStatus.NEEDS_ATTENTION
        )
        current = record.advance(
            status=status,
            compensated_components=compensated,
            errors=failure_errors,
        )
        self.store.put(current)
        return self._result(current)

    def _continue(
        self,
        record: DurableCommitRecord,
        *,
        atomic_operations: Mapping[str, Callable[[], object]],
        atomic_operation_factory: (
            Callable[[DurableCommitRecord, str], Callable[[], object] | None]
            | None
        ) = None,
        eventual_operations: Mapping[str, Callable[[], object]],
        compensations: Mapping[str, Callable[[], object]],
        invalidate: Callable[[str], object] | None,
    ) -> CrossStoreCommitResult:
        record = record.advance(status=DurableCommitStatus.COMMITTING)
        self.store.put(record)
        completed = list(record.completed_components)
        errors = list(record.errors)
        for component in record.atomic_components:
            if component in completed:
                continue
            operation = (
                atomic_operation_factory(record, component)
                if atomic_operation_factory is not None
                else atomic_operations.get(component)
            )
            if operation is None:
                errors.append(f"atomic: missing operation {component}")
                current = record.advance(
                    status=DurableCommitStatus.NEEDS_ATTENTION,
                    completed_components=completed,
                    errors=errors,
                )
                self.store.put(current)
                return self._result(current)
            try:
                operation()
            except Exception as exc:
                errors.append(
                    f"atomic: {component}: {type(exc).__name__}: {exc}")
                current = record.advance(
                    status=DurableCommitStatus.COMMITTING,
                    completed_components=completed,
                    errors=errors,
                )
                self.store.put(current)
                return self.abort(
                    current.transaction_id,
                    compensations=compensations,
                    errors=errors,
                )
            completed.append(component)
            record = record.advance(
                status=DurableCommitStatus.COMMITTING,
                completed_components=completed,
                errors=errors,
            )
            self.store.put(record)
        for component in record.eventual_components:
            operation = eventual_operations.get(component)
            if operation is None:
                errors.append(f"eventual: missing operation {component}")
                continue
            try:
                operation()
            except Exception as exc:
                errors.append(
                    f"eventual: {component}: {type(exc).__name__}: {exc}")
        raw_invalidation = record.metadata.get("derived_invalidation")
        invalidation = (
            raw_invalidation
            if isinstance(raw_invalidation, (list, tuple)) else ()
        )
        status = (
            DurableCommitStatus.NEEDS_ATTENTION
            if errors
            else DurableCommitStatus.ADOPTING
            if invalidation
            else DurableCommitStatus.COMMITTED
        )
        record = record.advance(
            status=status,
            completed_components=completed,
            errors=errors,
        )
        # ADOPTING persists the accepted write set before projections change.
        self.store.put(record)
        stale: list[object] = []
        if record.status is DurableCommitStatus.ADOPTING and invalidate is not None:
            for object_id in invalidation:
                try:
                    invalidate(str(object_id))
                    stale.append(object_id)
                except Exception as exc:
                    errors.append(
                        f"invalidate: {object_id}: "
                        f"{type(exc).__name__}: {exc}")
        elif record.status is DurableCommitStatus.ADOPTING and invalidation:
            errors.append("invalidate: callback missing")
        if errors:
            record = record.advance(
                status=DurableCommitStatus.NEEDS_ATTENTION,
                completed_components=completed,
                errors=errors,
            )
            self.store.put(record)
        elif record.status is DurableCommitStatus.ADOPTING:
            record = record.advance(
                status=DurableCommitStatus.COMMITTED,
                completed_components=completed,
                errors=errors,
            )
            self.store.put(record)
        result = self._result(record)
        return CrossStoreCommitResult(
            plan_id=result.plan_id,
            committed=(
                record.status is DurableCommitStatus.COMMITTED),
            atomic_components=result.atomic_components,
            eventual_components=result.eventual_components,
            compensated_components=result.compensated_components,
            stale_objects=tuple(str(item) for item in stale),
            errors=result.errors,
            metadata=dict(result.metadata),
        )

    def _revision_mismatch(
        self,
        record: DurableCommitRecord,
        revision_readers: Mapping[str, Callable[[], str]] | None,
    ) -> str:
        readers = dict(revision_readers or {})
        for component, expected in record.expected_revisions.items():
            reader = readers.get(component)
            if reader is None:
                continue
            actual = str(reader())
            if actual != expected:
                return (
                    f"revision mismatch: {component} "
                    f"expected={expected} actual={actual}")
        return ""

    def _compensate(
        self,
        completed: list[str],
        compensations: Mapping[str, Callable[[], object]],
        errors: list[str],
    ) -> tuple[str, ...]:
        result: list[str] = []
        for component in reversed(completed):
            operation = compensations.get(component)
            if operation is None:
                continue
            try:
                operation()
                result.append(component)
            except Exception as exc:
                errors.append(
                    f"compensate: {component}: "
                    f"{type(exc).__name__}: {exc}")
        return tuple(result)

    def _result(self, record: DurableCommitRecord) -> CrossStoreCommitResult:
        return CrossStoreCommitResult(
            plan_id=record.plan_id,
            committed=record.status is DurableCommitStatus.COMMITTED,
            atomic_components=record.completed_components,
            eventual_components=record.eventual_components,
            compensated_components=record.compensated_components,
            errors=record.errors,
            metadata={
                **dict(record.metadata),
                "transaction_id": record.transaction_id,
                "status": DurableCommitStatus(record.status).value,
                "session_id": record.session_id,
                "task_ids": list(record.task_ids),
            },
        )


__all__ = [
    "CrossStoreCommitFailed",
    "DurableCrossStoreCommitCoordinator",
    "LocalCrossStoreCommitCoordinator",
]
