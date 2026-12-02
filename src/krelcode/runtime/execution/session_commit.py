"""Recoverable Session commits across documents and multiple Tasks."""

from __future__ import annotations

from dataclasses import replace
from typing import Callable, Mapping, Protocol, Sequence

from ...contracts.business_document import (
    BusinessDocument,
    BusinessDocumentPatch,
    BusinessDocumentStorePort,
)
from ...contracts.durable_commit import DurableCommitRecord
from ...contracts.runtime import (
    RuntimeTask,
    RuntimeTaskState,
)
from ...contracts.session_commit import (
    SessionCommitRequest,
    SessionTaskUpdate,
)
from ...contracts.state_objects import (
    CrossStoreCommitPlan,
    CrossStoreCommitResult,
)
from ...contracts.task_lifecycle import TaskEventCursor
from ..state_consistency import DurableCrossStoreCommitCoordinator


class SessionTaskRuntimePort(Protocol):
    def inspect(self, task_id: str) -> RuntimeTaskState: ...

    def task(self, task_id: str) -> RuntimeTask: ...

    def record_event(
        self,
        task_id: str,
        payload: Mapping[str, object],
        *,
        event_type: str = "",
        event_id: str = "",
    ) -> TaskEventCursor: ...

    def read_events(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1_000,
    ) -> Sequence[Mapping[str, object]]: ...

    def update_state_pointer(
        self,
        task_id: str,
        **changes: object,
    ) -> object | None: ...


class SessionCommitError(RuntimeError):
    pass


class SessionCommitService:
    """Commit a business patch and ordered Task progress under one journal."""

    def __init__(
        self,
        coordinator: DurableCrossStoreCommitCoordinator,
        documents: BusinessDocumentStorePort,
        task_runtime: SessionTaskRuntimePort,
        *,
        invalidate: Callable[[str], object] | None = None,
    ) -> None:
        self.coordinator = coordinator
        self.documents = documents
        self.task_runtime = task_runtime
        self.invalidate = invalidate

    def commit(
        self,
        request: SessionCommitRequest,
    ) -> CrossStoreCommitResult:
        normalized = self._normalize_request(request)
        if (
            normalized.document_patch is None
            and not normalized.task_updates
        ):
            raise SessionCommitError("Session commit 没有任何待提交变化")
        if normalized.derived_invalidation and self.invalidate is None:
            raise SessionCommitError(
                "派生状态失效需要显式 invalidate callback")
        components: list[str] = []
        operations: dict[str, Callable[[], object]] = {}
        revisions: dict[str, str] = {}
        manifests: dict[str, Mapping[str, object]] = {}
        if normalized.document_patch is not None:
            component = "business_document"
            components.append(component)
            operations[component] = self._document_operation(
                normalized, normalized.document_patch)
            revisions[component] = str(
                normalized.document_patch.expected_generation)
            manifests[component] = normalized.document_patch.to_dict()
        for update in normalized.task_updates:
            component = self._task_component(update.task_id)
            components.append(component)
            operations[component] = self._task_operation(
                normalized, update)
            revisions[component] = str(update.expected_sequence)
            manifests[component] = update.to_dict()

        result = self.coordinator.commit(
            CrossStoreCommitPlan(
                plan_id=normalized.request_id,
                session_id=normalized.session_id,
                task_ids=normalized.task_ids,
                atomic_components=tuple(components),
                derived_invalidation=normalized.derived_invalidation,
                expected_revisions=revisions,
                component_manifests=manifests,
                metadata={
                    **dict(normalized.metadata),
                    "commit_kind": "session_changes",
                    "session_commit": normalized.to_dict(),
                },
            ),
            atomic_operations=operations,
            revision_readers={
                component: self._revision_reader(
                    normalized, component, manifest)
                for component, manifest in manifests.items()
            },
            invalidate=self.invalidate,
        )
        return replace(
            result,
            metadata={
                **dict(result.metadata),
                "session_commit_request_id": normalized.request_id,
            },
        )

    def recover_pending(self) -> tuple[CrossStoreCommitResult, ...]:
        return self.coordinator.recover_pending(
            atomic_operation_factory=self._recover_operation,
            invalidate=self.invalidate,
        )

    def _recover_operation(
        self,
        record: DurableCommitRecord,
        component: str,
    ) -> Callable[[], object] | None:
        if component == "state_pointer":
            manifest = record.component_manifests.get(component, {})
            task_id = str(manifest.get("task_id") or "")
            if not task_id and record.task_ids:
                task_id = record.task_ids[0]
            if not task_id:
                return None
            return lambda: self.task_runtime.update_state_pointer(task_id)
        raw_request = record.metadata.get("session_commit")
        if not isinstance(raw_request, Mapping):
            return None
        request = SessionCommitRequest.from_dict(raw_request)
        if component == "business_document":
            patch = request.document_patch
            if patch is None:
                return None
            return self._document_operation(request, patch)
        prefix = "task:"
        if not component.startswith(prefix):
            return None
        task_id = component[len(prefix):]
        update = next((
            item for item in request.task_updates
            if item.task_id == task_id
        ), None)
        if update is None:
            return None
        return self._task_operation(request, update)

    def _normalize_request(
        self,
        request: SessionCommitRequest,
    ) -> SessionCommitRequest:
        patch = request.document_patch
        if patch is None:
            return request
        if patch.actor_id and patch.actor_id != request.actor_id:
            raise SessionCommitError(
                "document patch actor 与 Session commit actor 不一致")
        resolved = replace(
            patch,
            actor_id=request.actor_id,
            patch_id=(
                patch.patch_id
                or f"{request.request_id}:document:{patch.document_id}"),
            task_id=patch.task_id or (
                request.task_ids[0] if request.task_ids else ""),
        )
        return replace(request, document_patch=resolved)

    def _document_revision(
        self,
        request: SessionCommitRequest,
        patch: BusinessDocumentPatch,
    ) -> str:
        document = self._require_document(request, patch.document_id)
        if self._document_patch_applied(patch):
            return str(patch.expected_generation)
        return str(document.generation)

    def _task_revision(self, update: SessionTaskUpdate) -> str:
        if self._event_exists(update.task_id, update.event_id):
            return str(update.expected_sequence)
        return str(self.task_runtime.inspect(update.task_id).sequence)

    def _revision_reader(
        self,
        request: SessionCommitRequest,
        component: str,
        manifest: Mapping[str, object],
    ) -> Callable[[], str]:
        if component == "business_document":
            patch = request.document_patch
            if patch is None:
                raise SessionCommitError("business_document 缺少 patch")
            return lambda: self._document_revision(request, patch)
        del manifest
        task_id = component[len("task:"):]
        update = next((
            item for item in request.task_updates
            if item.task_id == task_id
        ), None)
        if update is None:
            raise SessionCommitError(f"缺少 Task update: {task_id}")
        return lambda: self._task_revision(update)

    def _document_operation(
        self,
        request: SessionCommitRequest,
        patch: BusinessDocumentPatch,
    ) -> Callable[[], object]:
        def apply() -> BusinessDocument:
            document = self._require_document(request, patch.document_id)
            if self._document_patch_applied(patch):
                return document
            if document.generation != patch.expected_generation:
                raise SessionCommitError(
                    "BusinessDocument revision 冲突: "
                    f"{document.generation} != {patch.expected_generation}")
            return self.documents.commit(patch)

        return apply

    def _task_operation(
        self,
        request: SessionCommitRequest,
        update: SessionTaskUpdate,
    ) -> Callable[[], object]:
        def apply() -> TaskEventCursor:
            state = self.task_runtime.inspect(update.task_id)
            self._require_task_session(request, update.task_id, state)
            existing = self._existing_event_cursor(
                update.task_id, update.event_id)
            if existing is not None:
                return existing
            if update.require_terminal and not state.status.terminal:
                raise SessionCommitError(
                    f"Task 尚未终态: {update.task_id}")
            if state.sequence != update.expected_sequence:
                raise SessionCommitError(
                    "Task revision 冲突: "
                    f"{state.sequence} != {update.expected_sequence}")
            payload: dict[str, object] = dict(update.payload)
            payload.update({
                "session_commit_id": request.request_id,
                "session_id": request.session_id,
                "task_update_metadata": dict(update.metadata),
            })
            if request.document_patch is not None:
                document = self._require_document(
                    request, request.document_patch.document_id)
                payload["business_documents"] = [
                    document.reference().to_dict()]
            return self.task_runtime.record_event(
                update.task_id,
                payload,
                event_type=update.event_type,
                event_id=update.event_id,
            )

        return apply

    def _require_document(
        self,
        request: SessionCommitRequest,
        document_id: str,
    ) -> BusinessDocument:
        document = self.documents.get(document_id)
        if document is None:
            raise SessionCommitError(
                f"BusinessDocument 不存在: {document_id}")
        if document.session_id != request.session_id:
            raise SessionCommitError(
                "BusinessDocument 不属于当前 Session: "
                f"{document.session_id} != {request.session_id}")
        return document

    def _require_task_session(
        self,
        request: SessionCommitRequest,
        task_id: str,
        state: RuntimeTaskState,
    ) -> None:
        task = self.task_runtime.task(task_id)
        known = (
            task.origin_session_id
            or str(task.metadata.get("session_id") or "")
            or (
                state.checkpoint.session_id
                if state.checkpoint is not None else "")
        )
        if not known:
            raise SessionCommitError(
                f"Task {task_id} 没有可校验的 Session 身份")
        if known != request.session_id:
            raise SessionCommitError(
                f"Task {task_id} 不属于 Session {request.session_id}")

    def _document_patch_applied(
        self,
        patch: BusinessDocumentPatch,
    ) -> bool:
        check = getattr(self.documents, "patch_applied", None)
        return bool(
            check(patch.document_id, patch.patch_id)
            if callable(check) else False
        )

    def _event_exists(self, task_id: str, event_id: str) -> bool:
        return self._existing_event_cursor(task_id, event_id) is not None

    def _existing_event_cursor(
        self,
        task_id: str,
        event_id: str,
    ) -> TaskEventCursor | None:
        if not event_id:
            return None
        state = self.task_runtime.inspect(task_id)
        if state.event_cursor.event_id == event_id:
            return state.event_cursor
        for event in self.task_runtime.read_events(
            task_id,
            after_sequence=0,
            limit=100_000,
        ):
            if str(event.get("event_id") or "") == event_id:
                return TaskEventCursor.from_mapping(event)
        return None

    @staticmethod
    def _task_component(task_id: str) -> str:
        return f"task:{task_id}"


__all__ = [
    "SessionCommitError",
    "SessionCommitService",
    "SessionTaskRuntimePort",
]
