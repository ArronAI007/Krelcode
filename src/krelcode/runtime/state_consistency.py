"""Bounded cross-store commit coordination with compensation and invalidation."""

from __future__ import annotations

from typing import Callable, Mapping

from ..contracts.state_objects import (
    CrossStoreCommitPlan,
    CrossStoreCommitResult,
)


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
            metadata=dict(plan.metadata),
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


__all__ = ["CrossStoreCommitFailed", "LocalCrossStoreCommitCoordinator"]
