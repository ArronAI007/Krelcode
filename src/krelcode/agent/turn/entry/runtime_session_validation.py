"""Task/session start validation for the harness runtime."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

from krelcode.contracts.task_session_binding import TaskSessionBinding


class RuntimeSessionValidationMixin:
        def _validate_task_session_start(
            self,
            *,
            task_id: str,
            session_id: str,
            runtime_execution_id: str,
        ) -> None:
            if (
                self.task_session_bindings is None
                or self.task_runtime is None
                or not task_id
            ):
                return
            try:
                state = self.task_runtime.inspect(task_id)
            except KeyError:
                return
            binding = self.task_session_bindings.for_task(task_id)
            if binding is None:
                get_task = getattr(self.task_runtime, "task", None)
                task = get_task(task_id) if callable(get_task) else None
                origin_session_id = str(
                    getattr(task, "origin_session_id", "") or "")
                requested_session_id = str(session_id or "")
                if (
                    not origin_session_id
                    or not requested_session_id
                    or requested_session_id == origin_session_id
                ):
                    return
                raise RuntimeError(
                    f"Task {task_id} 跨 Session 继续需要显式 "
                    "TaskSessionBinding")
            identity = self.runtime_identity
            decision = self.task_session_bindings.verify(
                binding_id=binding.binding_id,
                task_id=task_id,
                session_id=session_id,
                tenant_id=identity.tenant_id,
                principal_id=identity.principal_id,
                checkpoint_id=(
                    state.checkpoint.checkpoint_id
                    if state.checkpoint is not None else ""),
                workspace_id=state.workspace_id,
                environment_id=state.environment_digest,
            )
            if not decision.allowed:
                raise RuntimeError(
                    "TaskSessionBinding 校验失败: "
                    + "; ".join(decision.reasons))
