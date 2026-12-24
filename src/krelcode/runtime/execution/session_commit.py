"""Recoverable Session commits across documents and multiple Tasks."""

from __future__ import annotations

from dataclasses import replace
from typing import Callable, Mapping, Sequence

from ...contracts.business_document import (
    BusinessDocument,
    BusinessDocumentPatch,
    BusinessDocumentStorePort,
)
from ...contracts.durable_commit import DurableCommitRecord
from krelcode.contracts.runtime_state import RuntimeTaskState
from krelcode.contracts.runtime_task import RuntimeTask
from ...contracts.session_commit import (
    SessionCommitEnvelope,
    SessionCommitEnvelopeStatus,
    SessionCommitEnvelopeStorePort,
    SessionCommitPort,
    SessionCommitRequest,
    SessionTaskRuntimePort,
    SessionTaskUpdate,
)
from krelcode.contracts.state_objects import CrossStoreCommitPlan
from krelcode.contracts.state_pointers import CrossStoreCommitResult
from krelcode.contracts.task_lifecycle import TaskEventCursor
from ..state_consistency import DurableCrossStoreCommitCoordinator


class SessionCommitError(RuntimeError):
    pass


class SessionCommitService(SessionCommitPort):
    """Commit a business patch and ordered Task progress under one journal.

    Implements :class:`~krelcode.contracts.session_commit.SessionCommitPort`; the
    coordinator, envelope store and document store are bound here, not in the
    harness."""

    def __init__(
        self,
        coordinator: DurableCrossStoreCommitCoordinator,
        documents: BusinessDocumentStorePort,
        task_runtime: SessionTaskRuntimePort,
        envelope_store: SessionCommitEnvelopeStorePort,
        *,
        invalidate: Callable[[str], object] | None = None,
    ) -> None:
        self.coordinator = coordinator
        self.documents = documents
        self.task_runtime = task_runtime
        self.envelope_store = envelope_store
        self.invalidate = invalidate

    def commit(
        self,
        request: SessionCommitRequest,
        *,
        invalidate: Callable[[str], object] | None = None,
    ) -> CrossStoreCommitResult:
        previous = self.invalidate
        self.invalidate = invalidate or previous
        try:
            return self._commit(request)
        finally:
            self.invalidate = previous

    def _commit(
        self,
        request: SessionCommitRequest,
    ) -> CrossStoreCommitResult:
        normalized = self._normalize_request(request)
        with self.envelope_store.locked(normalized.session_id):
            for task_id in normalized.task_ids:
                self.task_runtime.flush_progress(task_id)
            envelope = self.envelope_store.prepare(
                normalized)
            return self._drive_envelope(envelope)

    def recover_pending(
        self,
        *,
        invalidate: Callable[[str], object] | None = None,
    ) -> tuple[CrossStoreCommitResult, ...]:
        previous = self.invalidate
        self.invalidate = invalidate or previous
        try:
            return self._recover_pending()
        finally:
            self.invalidate = previous

    def _recover_pending(self) -> tuple[CrossStoreCommitResult, ...]:
        results = list(self.coordinator.recover_pending(
            record_filter=lambda record: (
                str(record.metadata.get("commit_kind") or "")
                != "session_changes"
            ),
            atomic_operation_factory=self._recover_operation,
            invalidate=self.invalidate,
        ))
        for envelope in self.envelope_store.list_unfinished():
            with self.envelope_store.locked(envelope.session_id):
                current = self.envelope_store.get(envelope.envelope_id)
                if current is None:
                    continue
                result = self._drive_envelope(current)
            if result.metadata.get("session_envelope_id"):
                results.append(result)
        return tuple(results)

    def _drive_envelope(
        self,
        envelope: SessionCommitEnvelope,
    ) -> CrossStoreCommitResult:
        if envelope.status in {
            SessionCommitEnvelopeStatus.ADOPTED,
            SessionCommitEnvelopeStatus.ABORTED,
            SessionCommitEnvelopeStatus.NEEDS_ATTENTION,
        }:
            return self._result_from_envelope(envelope)
        record = self._record_for_envelope(envelope)
        if record is not None:
            status = str(record.get("status") or "")
            if status == "committed":
                return self._mark_committed_and_adopt(envelope, record)
            if status in {"aborted", "needs_attention"}:
                return self._mark_uncommitted(envelope, record)
            if status in {"prepared", "committing", "adopting"}:
                self.coordinator.recover_pending(
                    record_filter=lambda item: (
                        str(item.metadata.get(
                            "session_envelope_id") or "")
                        == envelope.envelope_id
                    ),
                    atomic_operation_factory=self._recover_operation,
                    invalidate=self.invalidate,
                )
                recovered = self._record_for_envelope(envelope)
                if recovered is not None:
                    recovered_status = str(
                        recovered.get("status") or "")
                    if recovered_status == "committed":
                        return self._mark_committed_and_adopt(
                            envelope, recovered)
                    if recovered_status in {
                        "aborted", "needs_attention",
                    }:
                        return self._mark_uncommitted(
                            envelope, recovered)
                return self._result_from_record(envelope, record)
        return self._execute_envelope(
            envelope.advance(status=SessionCommitEnvelopeStatus.COMMITTING))

    def _execute_envelope(
        self,
        envelope: SessionCommitEnvelope,
    ) -> CrossStoreCommitResult:
        self.envelope_store.put(envelope)
        normalized = envelope.request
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
                    "session_envelope_id": envelope.envelope_id,
                    "session_sequence": envelope.session_sequence,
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
        result = replace(
            result,
            metadata={
                **dict(result.metadata),
                "session_commit_request_id": normalized.request_id,
                "session_envelope_id": envelope.envelope_id,
                "session_sequence": envelope.session_sequence,
            },
        )
        transaction_id = str(result.metadata.get("transaction_id") or "")
        if result.committed:
            current = envelope.advance(
                status=SessionCommitEnvelopeStatus.COMMITTED,
                transaction_id=transaction_id,
                result=result.to_dict(),
            )
            self.envelope_store.put(current)
            return self._adopt_envelope(current, result)
        current = envelope.advance(
            status=SessionCommitEnvelopeStatus.NEEDS_ATTENTION,
            transaction_id=transaction_id,
            result=result.to_dict(),
            errors=result.errors,
        )
        self.envelope_store.put(current)
        return result

    def _mark_committed_and_adopt(
        self,
        envelope: SessionCommitEnvelope,
        record: Mapping[str, object],
    ) -> CrossStoreCommitResult:
        result = self._result_from_record(envelope, record)
        current = envelope.advance(
            status=SessionCommitEnvelopeStatus.COMMITTED,
            transaction_id=str(record.get("transaction_id") or ""),
            result=result.to_dict(),
            errors=result.errors,
        )
        self.envelope_store.put(current)
        return self._adopt_envelope(current, result)

    def _mark_uncommitted(
        self,
        envelope: SessionCommitEnvelope,
        record: Mapping[str, object],
    ) -> CrossStoreCommitResult:
        result = self._result_from_record(envelope, record)
        status = (
            SessionCommitEnvelopeStatus.ABORTED
            if str(record.get("status") or "") == "aborted"
            else SessionCommitEnvelopeStatus.NEEDS_ATTENTION
        )
        current = envelope.advance(
            status=status,
            transaction_id=str(record.get("transaction_id") or ""),
            result=result.to_dict(),
            errors=result.errors,
        )
        self.envelope_store.put(current)
        return result

    def _adopt_envelope(
        self,
        envelope: SessionCommitEnvelope,
        result: CrossStoreCommitResult,
    ) -> CrossStoreCommitResult:
        for task_id in envelope.request.task_ids:
            self.task_runtime.publish_task_state(task_id)
        current = envelope.advance(
            status=SessionCommitEnvelopeStatus.ADOPTED,
            result=result.to_dict(),
            errors=result.errors,
        )
        self.envelope_store.put(current)
        return result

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
            if update.side_effect_ids:
                payload["side_effect_ids"] = list(update.side_effect_ids)
            if update.plan_control:
                payload["plan_control"] = dict(update.plan_control)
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
                publish_notification=False,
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

    def _record_for_envelope(
        self,
        envelope: SessionCommitEnvelope,
    ) -> Mapping[str, object] | None:
        list_all = getattr(self.coordinator.store, "list_all", None)
        if not callable(list_all):
            return None
        records = list_all()
        for record in reversed(records):
            metadata = getattr(record, "metadata", {})
            if (
                isinstance(metadata, Mapping)
                and str(metadata.get("session_envelope_id") or "")
                == envelope.envelope_id
            ):
                if hasattr(record, "to_dict"):
                    value = record.to_dict()
                    return value if isinstance(value, Mapping) else None
        return None

    def _result_from_record(
        self,
        envelope: SessionCommitEnvelope,
        record: Mapping[str, object],
    ) -> CrossStoreCommitResult:
        status = str(record.get("status") or "needs_attention")
        return CrossStoreCommitResult(
            plan_id=str(record.get("plan_id") or envelope.request.request_id),
            committed=status == "committed",
            atomic_components=_strings(
                record.get("completed_components")),
            eventual_components=_strings(
                record.get("eventual_components")),
            compensated_components=_strings(
                record.get("compensated_components")),
            errors=_strings(record.get("errors")),
            metadata={
                **dict(envelope.request.metadata),
                "transaction_id": str(
                    record.get("transaction_id") or ""),
                "status": status,
                "session_id": envelope.session_id,
                "task_ids": list(envelope.request.task_ids),
                "session_envelope_id": envelope.envelope_id,
                "session_sequence": envelope.session_sequence,
            },
        )

    def _result_from_envelope(
        self,
        envelope: SessionCommitEnvelope,
    ) -> CrossStoreCommitResult:
        raw = envelope.result
        return CrossStoreCommitResult(
            plan_id=str(
                raw.get("plan_id") or envelope.request.request_id),
            committed=(
                envelope.status is SessionCommitEnvelopeStatus.ADOPTED
                and not envelope.errors
            ),
            atomic_components=_strings(raw.get("atomic_components")),
            eventual_components=_strings(raw.get("eventual_components")),
            compensated_components=_strings(
                raw.get("compensated_components")),
            stale_objects=_strings(raw.get("stale_objects")),
            errors=envelope.errors or _strings(raw.get("errors")),
            metadata={
                **dict(_mapping(raw.get("metadata"))),
                "session_envelope_id": envelope.envelope_id,
                "session_sequence": envelope.session_sequence,
            },
        )

    @staticmethod
    def _task_component(task_id: str) -> str:
        return f"task:{task_id}"


def _mapping(value: object) -> Mapping[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _strings(value: object) -> tuple[str, ...]:
    return tuple(
        str(item) for item in value
        if str(item).strip()
    ) if isinstance(value, (list, tuple)) else ()


__all__ = [
    "SessionCommitError",
    "SessionCommitService",
    "SessionTaskRuntimePort",
]
