"""Task/session start validation for the harness runtime."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

from typing import Callable, Mapping, Optional, cast

from krelcode.contracts.business_document import (
    BusinessDocument,
    BusinessDocumentMigration,
    BusinessDocumentPatch,
    BusinessDocumentSchema,
)
from krelcode.contracts.runtime_ports import RuntimeContinuationPort
from krelcode.contracts.runtime_state import RuntimeTaskState
from krelcode.contracts.session_commit import (
    SessionCommitPort,
    SessionCommitRequest,
)
from krelcode.contracts.state_pointers import CrossStoreCommitResult
from krelcode.contracts.task_phase import TaskPhaseDescriptor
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

        def set_continuation(
            self,
            continuation: Optional[RuntimeContinuationPort],
        ) -> None:
            self.query_engine.continuation = continuation

        def bind_task_session(
            self,
            binding: TaskSessionBinding,
        ) -> TaskSessionBinding:
            if self.task_session_bindings is None:
                raise RuntimeError("TaskSessionBinding store 未配置")
            return self.task_session_bindings.bind(binding)

        def task_session_binding(
            self,
            task_id: str,
        ) -> TaskSessionBinding | None:
            if self.task_session_bindings is None:
                return None
            return self.task_session_bindings.for_task(task_id)

        def revoke_task_session(
            self,
            binding_id: str,
            *,
            actor_id: str,
            reason: str,
        ) -> TaskSessionBinding:
            if self.task_session_bindings is None:
                raise RuntimeError("TaskSessionBinding store 未配置")
            return self.task_session_bindings.revoke(
                binding_id,
                actor_id=actor_id,
                reason=reason,
            )

        def register_business_document_schema(
            self,
            schema: BusinessDocumentSchema,
        ) -> None:
            if self.business_documents is None:
                raise RuntimeError("BusinessDocument store 未配置")
            register = getattr(self.business_documents, "register_schema", None)
            if not callable(register):
                raise RuntimeError("BusinessDocument schema registry unavailable")
            register(schema)

        def register_business_document_migration(
            self,
            migration: BusinessDocumentMigration,
        ) -> None:
            if self.business_documents is None:
                raise RuntimeError("BusinessDocument store 未配置")
            register = getattr(
                self.business_documents, "register_migration", None)
            if not callable(register):
                raise RuntimeError(
                    "BusinessDocument migration registry unavailable")
            register(migration)

        def create_business_document(
            self,
            document: BusinessDocument,
        ) -> BusinessDocument:
            if self.business_documents is None:
                raise RuntimeError("BusinessDocument store 未配置")
            create = getattr(self.business_documents, "create", None)
            if not callable(create):
                raise RuntimeError("BusinessDocument create unavailable")
            return cast(BusinessDocument, create(document))

        def commit_business_document(
            self,
            patch: BusinessDocumentPatch,
        ) -> BusinessDocument:
            if self.business_documents is None:
                raise RuntimeError("BusinessDocument store 未配置")
            return self.business_documents.commit(patch)

        def business_document(
            self,
            document_id: str,
        ) -> BusinessDocument | None:
            if self.business_documents is None:
                return None
            return self.business_documents.get(document_id)

        def record_task_phase(
            self,
            task_id: str,
            phase: TaskPhaseDescriptor | Mapping[str, object],
            *,
            event_id: str = "",
            event_type: str = "task_phase",
            payload: Mapping[str, object] | None = None,
            publish_notification: bool = True,
        ) -> RuntimeTaskState:
            if self.task_runtime is None:
                raise RuntimeError("Runtime 未配置 task runtime")
            return self.task_runtime.record_task_phase(
                task_id,
                phase,
                event_id=event_id,
                event_type=event_type,
                payload=payload,
                publish_notification=publish_notification,
            )

        def task_phase(self, task_id: str) -> TaskPhaseDescriptor | None:
            if self.task_runtime is None:
                return None
            return self.task_runtime.inspect(task_id).phase

        def commit_session_changes(
            self,
            request: SessionCommitRequest,
            *,
            invalidate: Callable[[str], object] | None = None,
        ) -> CrossStoreCommitResult:
            """Commit a document patch and ordered Task events as one Session change."""
            return self._require_session_commit().commit(
                request, invalidate=invalidate)

        def recover_pending_commits(
            self,
            *,
            invalidate: Callable[[str], object] | None = None,
        ) -> tuple[str, ...]:
            results = self._require_session_commit().recover_pending(
                invalidate=invalidate)
            return tuple(
                str(result.metadata.get("transaction_id") or "")
                for result in results
                if result.metadata.get("transaction_id")
            )

        def _require_session_commit(self) -> SessionCommitPort:
            if self.session_commit is None:
                raise RuntimeError("Session commit 端口未配置")
            return self.session_commit

