"""Authoritative scoped JSONL storage and bounded entry mutation."""

from __future__ import annotations

from ..core.layout import WorkspaceLayout
import json
import re
import threading
import time
import uuid
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import ContextManager, Iterable, List, Mapping, Optional

from ..core.redact import MASK, SecretRedactor
from ..core.file_lock import InterProcessFileLock
from krelcode.contracts.state_objects import StateObjectStatus
from .memory_record_codec import MemoryStoreRecordMixin
from .memory_metadata_index import LocalMemoryMetadataIndex
from .memory_retrieval import (
    LocalBm25MemoryAdapter,
    LocalEntityRelationMemoryAdapter,
    MemoryRetrievalAdapters,
    MemoryScoreBreakdown,
    MemorySearchHit,
    adapter_scores,
    reciprocal_rank_fusion,
    score_memory_entry,
)
from .memory_time_utils import parse_memory_timestamp
from .memory_temporal import search_entry_allowed
from .memory_models import (
    INJECT_ENTRIES,
    MAX_ENTRIES,
    MAX_ENTRY_CHARS,
    MAX_TAG_CHARS,
    MAX_WHY_CHARS,
    MEMORY_SCOPE_ORDER,
    STRUCTURED_MEMORY_TYPES,
    _SAFE_SESSION_ID_RE,
    _SENSITIVE_METADATA_KEY_RE,
    MemoryClass,
    MemoryEntry,
    MemoryKind,
    MemoryBoundaryPolicy,
    MemoryOrigin,
    MemoryClass,
    MemoryReviewState,
    MemoryRevisionConflict,
    MemoryScope,
    MemoryStabilityLayer,
    MemoryType,
    coerce_memory_kind,
    coerce_memory_class,
    coerce_memory_origin,
    coerce_memory_stability_layer,
    coerce_memory_scope,
    coerce_memory_type,
    default_user_memory_path,
    memory_lifecycle_score,
    memory_asset_active,
    memory_asset_allowed,
    memory_entry_state_object,
    validate_memory_structure,
)
from ..contracts.asset import AssetSensitivity
from ..contracts.memory_governance import MemoryAccessGrant
from .memory_utils import memory_digest, normalize_memory_text, sanitize_memory_text
from .memory_store_guards import (
    assert_memory_writable,
    copy_session_memory,
    memory_is_tombstoned,
)
from .memory_tombstones import LocalMemoryTombstoneRegistry
class MemoryStoreStorageMixin(MemoryStoreRecordMixin):
    """Manage user/project/session memory with common bounds and redaction."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        redactor: Optional[SecretRedactor] = None,
        path: Optional[Path] = None,
        user_path: Optional[Path] = None,
        session_id: Optional[str] = None,
        metadata_index: LocalMemoryMetadataIndex | None = None,
        retrieval_adapters: MemoryRetrievalAdapters | None = None,
        revalidate_on_search: bool = False,
        tombstone_registry: LocalMemoryTombstoneRegistry | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root)
        self.project_path = Path(path) if path is not None else (
            WorkspaceLayout.for_workspace(self.workspace_root).memory_entries)
        # ``path`` is retained as the historical project-store override.
        self.path = self.project_path
        self.user_path = (
            Path(user_path).expanduser()
            if user_path is not None else default_user_memory_path())
        self.tombstone_registry = tombstone_registry or (
            LocalMemoryTombstoneRegistry(
                self.project_path,
                user_path=self.user_path,
            ))
        self.metadata_index = metadata_index or LocalMemoryMetadataIndex(
            self.project_path.parent / "memory-index.sqlite3")
        self.retrieval_adapters = retrieval_adapters or MemoryRetrievalAdapters(
            bm25=LocalBm25MemoryAdapter(),
            vector=None,
            relation=LocalEntityRelationMemoryAdapter(),
        )
        self.revalidate_on_search = bool(revalidate_on_search)
        self.redactor = redactor
        self.state_object_catalog: object | None = None
        self.writer_id = f"memory-{uuid.uuid4().hex[:12]}"
        self._session_id: Optional[str] = None
        self._session_entries: list[MemoryEntry] = []
        self._session_revision = 0
        self._lock = threading.RLock()
        self._mutation_latencies_ms: dict[str, float] = {}
        if session_id is not None:
            self.bind_session(session_id)
        self._ensure_metadata_index()

    @property
    def session_id(self) -> Optional[str]:
        return self._session_id

    @property
    def memory_dir(self) -> Path:
        return self.project_path.parent

    @property
    def index_path(self) -> Path:
        return self.memory_dir / "MEMORY.md"

    @property
    def topics_dir(self) -> Path:
        return self.memory_dir / "topics"

    @property
    def user_index_path(self) -> Path:
        return self.user_path.parent / "MEMORY.md"

    @property
    def user_topics_dir(self) -> Path:
        return self.user_path.parent / "topics"

    @property
    def user_memory_dir(self) -> Path:
        return self.user_path.parent

    @property
    def session_path(self) -> Optional[Path]:
        if self._session_id is None:
            return None
        return self.project_path.parent / "sessions" / f"{self._session_id}.jsonl"

    def _ensure_metadata_index(self) -> None:
        counts = getattr(self.metadata_index, "counts", None)
        rebuild = getattr(self.metadata_index, "rebuild_from_files", None)
        if not callable(counts) or not callable(rebuild):
            return
        try:
            if int(counts().get("total", 0)) > 0:
                return
            paths = [self.project_path, self.user_path]
            sessions = self.project_path.parent / "sessions"
            if sessions.is_dir():
                paths.extend(sorted(sessions.glob("*.jsonl")))
            rebuild(tuple(paths), tombstone_registry=self.tombstone_registry)
        except Exception:
            pass

    def _index_entry(self, entry: MemoryEntry) -> None:
        if memory_is_tombstoned(self.tombstone_registry, entry):
            return
        upsert = getattr(self.metadata_index, "upsert", None)
        if callable(upsert):
            try:
                upsert(entry)
            except Exception:
                pass
        catalog_put = getattr(self.state_object_catalog, "put", None)
        if callable(catalog_put):
            try:
                catalog_put(memory_entry_state_object(entry))
            except Exception:
                pass

    def _delete_index_entry(self, entry_id: str) -> None:
        delete = getattr(self.metadata_index, "delete", None)
        if callable(delete):
            try:
                delete(entry_id)
            except Exception:
                pass
        mark_stale = getattr(
            self.state_object_catalog, "mark_derived_stale", None)
        if callable(mark_stale):
            try:
                mark_stale(entry_id)
            except KeyError:
                pass

    def record_catalog_access(
        self,
        entry_items: Iterable[MemoryEntry],
        *,
        principal_id: str = "",
        workspace_id: str = "",
        agent_id: str = "",
        task_id: str = "",
        execution_id: str = "",
    ) -> None:
        record_access = getattr(
            self.state_object_catalog, "record_access", None)
        if not callable(record_access):
            return
        for entry in entry_items:
            try:
                record_access(
                    entry.id,
                    principal_id=(
                        principal_id
                        or (
                            entry.asset.user_id
                            if entry.asset is not None else ""
                        )
                    ),
                    workspace_id=(
                        workspace_id
                        or str(entry.metadata.get("workspace_id") or "")
                    ),
                    agent_id=(
                        agent_id
                        or str(entry.metadata.get("agent_id") or "")
                    ),
                    task_id=(
                        task_id
                        or str(entry.metadata.get("task_id") or "")
                    ),
                    execution_id=(
                        execution_id
                        or str(entry.metadata.get("execution_id") or "")
                    ),
                )
            except KeyError:
                continue

    def _is_tombstoned(self, entry: MemoryEntry) -> bool:
        return memory_is_tombstoned(self.tombstone_registry, entry)

    def revision(self, scope: MemoryScope | str = MemoryScope.PROJECT) -> int:
        normalized = coerce_memory_scope(scope)
        if normalized is MemoryScope.SESSION:
            return self._session_revision
        path = self.scope_path(normalized)
        if path is None:
            return self._session_revision
        revision_path = path.with_suffix(path.suffix + ".revision")
        try:
            return max(0, int(revision_path.read_text(
                encoding="utf-8").strip()))
        except (OSError, ValueError):
            return 0

    def _assert_revision(
        self,
        scope: MemoryScope,
        expected: Optional[int],
    ) -> int:
        current = self.revision(scope)
        if expected is not None and int(expected) != current:
            raise MemoryRevisionConflict(scope, int(expected), current)
        return current

    def _set_revision(self, scope: MemoryScope, revision: int) -> None:
        if scope is MemoryScope.SESSION:
            self._session_revision = max(0, int(revision))
            return
        path = self.scope_path(scope)
        if path is None:
            self._session_revision = max(0, int(revision))
            return
        revision_path = path.with_suffix(path.suffix + ".revision")
        revision_path.parent.mkdir(parents=True, exist_ok=True)
        temp = revision_path.with_name(
            f".{revision_path.name}.tmp-{uuid.uuid4().hex[:8]}")
        try:
            temp.write_text(f"{max(0, int(revision))}\n", encoding="utf-8")
            temp.replace(revision_path)
        finally:
            try:
                temp.unlink()
            except OSError:
                pass

    def _scope_lock(self, scope: MemoryScope) -> ContextManager[object]:
        path = self.scope_path(scope)
        if path is None:
            return nullcontext()
        return InterProcessFileLock(
            path.with_name(path.name + ".lock"))

    def bind_session(self, session_id: str) -> None:
        """Attach this store to a persisted session and flush pending entries."""
        normalized = _SAFE_SESSION_ID_RE.sub("_", str(session_id).strip())[:128]
        if not normalized or normalized in {".", ".."}:
            raise ValueError("session_id 不能为空或包含非法路径片段")
        with self._lock:
            if normalized == self._session_id:
                return
            pending = tuple(self._session_entries)
            self._session_id = normalized
            self._session_entries = []
            for entry in pending:
                self._append_entry(entry)
            if pending:
                self._set_revision(
                    MemoryScope.SESSION, self._session_revision + 1)
                try:
                    self.refresh_markdown_views()
                except OSError:
                    pass

    def copy_session(self, source_session_id: str, target_session_id: str) -> bool:
        """Copy session-scoped memory into a fork without sharing future writes."""
        return copy_session_memory(
            self, source_session_id, target_session_id)

    def scope_path(self, scope: MemoryScope | str) -> Optional[Path]:
        normalized = coerce_memory_scope(scope)
        if normalized is MemoryScope.USER:
            return self.user_path
        if normalized is MemoryScope.PROJECT:
            return self.project_path
        return self.session_path

    def _safe_scope_path(
        self,
        scope: MemoryScope | str,
        path: Optional[Path],
    ) -> bool:
        """Reject final-component and parent-directory symlink escapes."""
        if path is None:
            return True
        normalized = coerce_memory_scope(scope)
        try:
            if path.is_symlink() or path.parent.is_symlink():
                return False
            if normalized in {MemoryScope.PROJECT, MemoryScope.SESSION}:
                root = self.workspace_root.resolve()
                resolved = path.resolve(strict=False)
                if resolved != root and root not in resolved.parents:
                    return False
        except (OSError, RuntimeError, ValueError):
            return False
        return True

    def _sanitize(self, text: str) -> str:
        normalized = " ".join(str(text).split())
        if not normalized:
            raise ValueError("记忆内容不能为空")
        if len(normalized) > MAX_ENTRY_CHARS:
            raise ValueError(f"记忆内容不能超过 {MAX_ENTRY_CHARS} 字符")
        return sanitize_memory_text(
            normalized, redactor=self.redactor, max_chars=MAX_ENTRY_CHARS)

    def _sanitize_tag(self, value: object) -> str:
        tag = " ".join(str(value).split())[:MAX_TAG_CHARS]
        if not tag:
            return ""
        return sanitize_memory_text(
            tag, redactor=self.redactor, max_chars=MAX_TAG_CHARS)

    def _sanitize_metadata(self, value: object, *, depth: int = 0) -> object:
        """Recursively redact bounded metadata values before persistence."""
        if depth >= 4:
            return MASK
        if isinstance(value, str):
            if not value.strip():
                return ""
            return sanitize_memory_text(
                value, redactor=self.redactor, max_chars=MAX_ENTRY_CHARS)
        if isinstance(value, Mapping):
            sanitized: dict[str, object] = {}
            for key, item in list(value.items())[:64]:
                if not str(key).strip():
                    continue
                safe_key = sanitize_memory_text(
                    str(key), redactor=self.redactor, max_chars=MAX_TAG_CHARS)
                if safe_key:
                    sanitized[safe_key] = (
                        MASK if _SENSITIVE_METADATA_KEY_RE.search(safe_key)
                        else self._sanitize_metadata(item, depth=depth + 1)
                    )
            return sanitized
        if isinstance(value, (list, tuple)):
            return [
                self._sanitize_metadata(item, depth=depth + 1)
                for item in list(value)[:64]
            ]
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return sanitize_memory_text(
            str(value), redactor=self.redactor, max_chars=MAX_ENTRY_CHARS)

    @staticmethod
    def _coerce_scopes(
        scopes: Optional[Iterable[MemoryScope | str]],
    ) -> tuple[MemoryScope, ...]:
        if scopes is None:
            return MEMORY_SCOPE_ORDER
        selected = {coerce_memory_scope(scope) for scope in scopes}
        return tuple(scope for scope in MEMORY_SCOPE_ORDER if scope in selected)

    def list(
        self,
        *,
        limit: int = INJECT_ENTRIES,
        scopes: Optional[Iterable[MemoryScope | str]] = None,
        include_inactive: bool = False,
    ) -> tuple[MemoryEntry, ...]:
        """Return merged entries in chronological order (oldest first)."""
        selected = self._coerce_scopes(scopes)
        with self._lock:
            ordered: list[tuple[str, int, int, MemoryEntry]] = []
            for scope_rank, scope in enumerate(selected):
                for index, entry in enumerate(self._load_scope(scope)):
                    if (
                        not include_inactive
                        and StateObjectStatus(entry.lifecycle_status) in {
                            StateObjectStatus.SUPERSEDED,
                            StateObjectStatus.READ_BLOCKED,
                            StateObjectStatus.DELETED,
                        }
                    ):
                        continue
                    ordered.append((
                        entry.created_at, scope_rank, index, entry))
        ordered.sort(key=lambda item: item[:3])
        entries = [item[3] for item in ordered]
        if limit > 0:
            entries = entries[-limit:]
        return tuple(entries)

    def _append_entry(self, entry: MemoryEntry) -> None:
        assert_memory_writable(self.tombstone_registry, entry)
        scope = coerce_memory_scope(entry.scope)
        path = self.scope_path(scope)
        if path is None:
            self._session_entries.append(entry)
            if len(self._session_entries) > MAX_ENTRIES:
                self._session_entries = self._bounded_entries(
                    self._session_entries)
            self._index_entry(entry)
            return
        if not self._safe_scope_path(scope, path):
            raise ValueError("记忆文件路径不安全或为符号链接")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(
                entry.as_record(), ensure_ascii=False, sort_keys=True) + "\n")
        self._index_entry(entry)

    def add(
        self,
        text: str,
        *,
        scope: MemoryScope | str = MemoryScope.PROJECT,
        kind: MemoryKind | str = MemoryKind.NOTE,
        memory_type: MemoryType | str = MemoryType.REFERENCE,
        origin: MemoryOrigin | str = MemoryOrigin.UNSPECIFIED,
        stability_layer: MemoryStabilityLayer | str = (
            MemoryStabilityLayer.UNSPECIFIED),
        topic: str = "",
        why: str = "",
        how_to_apply: str = "",
        tags: Iterable[str] = (),
        source: str = "manual",
        metadata: Optional[Mapping[str, object]] = None,
        pinned: bool = False,
        valid_from: str = "",
        valid_to: str = "",
        deduplicate: bool = False,
        expected_revision: Optional[int] = None,
        memory_class: MemoryClass | str = MemoryClass.SEMANTIC,
        confidence: float = 0.5,
        applicability: str = "",
        source_event_id: str = "",
        conflict_ids: Iterable[str] = (),
        supersedes: Iterable[str] = (),
        review_state: MemoryReviewState | str = MemoryReviewState.ACTIVE,
        last_outcome: str = "",
        lifecycle_status: StateObjectStatus | str = StateObjectStatus.ACTIVE,
    ) -> MemoryEntry:
        started = time.perf_counter()
        normalized_scope = coerce_memory_scope(scope)
        normalized_type = coerce_memory_type(memory_type)
        normalized_class = coerce_memory_class(memory_class)
        if normalized_class is MemoryClass.WORKING:
            raise ValueError(
                "Working Memory 必须保存在 Working Context 或 Workspace，"
                "不能写入长期 Memory Store")
        safe_text = self._sanitize(text)
        safe_why = ""
        safe_how = ""
        if str(why).strip():
            safe_why = sanitize_memory_text(
                why, redactor=self.redactor, max_chars=MAX_WHY_CHARS)
        if str(how_to_apply).strip():
            safe_how = sanitize_memory_text(
                how_to_apply,
                redactor=self.redactor,
                max_chars=MAX_WHY_CHARS,
            )
        validate_memory_structure(normalized_type, safe_why, safe_how)
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        safe_metadata = self._sanitize_metadata(dict(metadata or {}))
        if isinstance(safe_metadata, dict):
            if (
                normalized_scope is MemoryScope.PROJECT
                and not safe_metadata.get("project_id")
            ):
                safe_metadata["project_id"] = str(self.workspace_root)
            if (
                normalized_scope is MemoryScope.SESSION
                and self.session_id
                and not safe_metadata.get("session_id")
            ):
                safe_metadata["session_id"] = self.session_id
        if normalized_class is MemoryClass.PROCEDURAL:
            if not safe_how:
                raise ValueError("Procedural Memory 必须提供 how_to_apply")
            safe_metadata = {
                **(safe_metadata if isinstance(safe_metadata, dict) else {}),
                "promotion_target": "skill",
            }
        resolved_origin = coerce_memory_origin(origin)
        resolved_stability = coerce_memory_stability_layer(stability_layer)
        MemoryBoundaryPolicy.validate(
            scope=normalized_scope,
            origin=resolved_origin,
            stability_layer=resolved_stability,
            metadata=(
                safe_metadata
                if isinstance(safe_metadata, Mapping) else {}),
        )
        entry = MemoryEntry(
            id=f"{normalized_scope.value}-{uuid.uuid4().hex[:12]}",
            text=safe_text,
            created_at=now,
            scope=normalized_scope,
            kind=coerce_memory_kind(kind),
            memory_type=normalized_type,
            origin=resolved_origin,
            stability_layer=resolved_stability,
            topic=topic,
            why=safe_why,
            how_to_apply=safe_how,
            source=source,
            tags=tuple(self._sanitize_tag(tag) for tag in tags),
            metadata=safe_metadata if isinstance(safe_metadata, dict) else {},
            pinned=pinned,
            valid_from=valid_from,
            valid_to=valid_to,
            writer_id=self.writer_id,
            memory_class=normalized_class,
            confidence=confidence,
            applicability=applicability or safe_how,
            source_event_id=source_event_id,
            conflict_ids=tuple(conflict_ids),
            supersedes=tuple(supersedes),
            review_state=review_state,
            lifecycle_status=lifecycle_status,
            last_outcome=last_outcome,
        )
        with self._lock, self._scope_lock(normalized_scope):
            current_revision = self._assert_revision(
                normalized_scope, expected_revision)
            assert_memory_writable(self.tombstone_registry, entry)
            if deduplicate:
                digest = memory_digest(safe_text)
                for existing in self._load_scope(normalized_scope):
                    if memory_digest(existing.text) == digest:
                        self._record_mutation_latency(existing.id, started)
                        return existing
            entry = replace(
                entry,
                revision=current_revision + 1,
                writer_id=self.writer_id,
            )
            self._append_entry(entry)
            try:
                self._compact_if_needed(normalized_scope)
            except OSError:
                # The append already succeeded; compaction is best-effort.
                pass
            self._set_revision(normalized_scope, current_revision + 1)
            try:
                self.refresh_index_views()
                self.refresh_topic_for_entry(entry)
            except OSError:
                # JSONL remains authoritative. A later mutation or explicit
                # refresh can regenerate the Markdown views.
                pass
        self._record_mutation_latency(entry.id, started)
        return entry

    def _replace_entry(
        self,
        entry: MemoryEntry,
        *,
        expected_revision: Optional[int] = None,
    ) -> MemoryEntry:
        """Atomically replace one entry in its authoritative scope."""
        started = time.perf_counter()
        scope = coerce_memory_scope(entry.scope)
        path = self.scope_path(scope)
        with self._lock, self._scope_lock(scope):
            current_revision = self._assert_revision(
                scope, expected_revision)
            entries = self._load_scope(scope)
            if not any(item.id == entry.id for item in entries):
                raise KeyError(entry.id)
            next_revision = entry.revision + 1
            asset = (
                replace(entry.asset, version=str(next_revision))
                if entry.asset is not None else None
            )
            entry = replace(
                entry,
                revision=next_revision,
                writer_id=self.writer_id,
                asset=asset,
            )
            updated = [
                entry if item.id == entry.id else item for item in entries]
            if path is None:
                self._session_entries = updated
            else:
                self._write_scope(path, updated)
            self._index_entry(entry)
            self._set_revision(scope, current_revision + 1)
            try:
                self.refresh_index_views()
            except OSError:
                pass
        self._record_mutation_latency(entry.id, started)
        return entry

    def mutation_latency_ms(self, entry_id: str) -> float:
        return round(self._mutation_latencies_ms.get(
            str(entry_id or ""), 0.0), 3)

    def _record_mutation_latency(
        self,
        entry_id: str,
        started: float,
    ) -> None:
        self._mutation_latencies_ms[str(entry_id)] = max(
            0.0, (time.perf_counter() - started) * 1000.0)

    def correct(
        self,
        entry_id: str,
        text: str,
        *,
        why: Optional[str] = None,
        how_to_apply: Optional[str] = None,
        reason: str = "",
        scope: Optional[MemoryScope | str] = None,
        expected_revision: Optional[int] = None,
    ) -> Optional[MemoryEntry]:
        """Correct an active memory while preserving revision history."""
        target = str(entry_id or "").strip()
        if not target:
            return None
        safe_text = self._sanitize(text)
        if not safe_text:
            raise ValueError("纠正后的 Memory 正文不能为空")
        selected = (
            (coerce_memory_scope(scope),)
            if scope is not None else MEMORY_SCOPE_ORDER)
        for current_scope in selected:
            entry = next(
                (item for item in self._load_scope(current_scope)
                 if item.id == target),
                None,
            )
            if entry is None:
                continue
            safe_why = (
                sanitize_memory_text(
                    why, redactor=self.redactor, max_chars=MAX_WHY_CHARS)
                if why is not None else entry.why
            )
            safe_how = (
                sanitize_memory_text(
                    how_to_apply,
                    redactor=self.redactor,
                    max_chars=MAX_WHY_CHARS,
                )
                if how_to_apply is not None else entry.how_to_apply
            )
            validate_memory_structure(
                coerce_memory_type(entry.memory_type), safe_why, safe_how)
            metadata = self._sanitize_metadata({
                **dict(entry.metadata),
                "corrected_at": datetime.now().astimezone().isoformat(
                    timespec="seconds"),
                "correction_count": int(
                    str(entry.metadata.get("correction_count") or 0)) + 1,
                "last_correction_reason": sanitize_memory_text(
                    reason, redactor=self.redactor,
                    max_chars=MAX_WHY_CHARS),
            })
            return self._replace_entry(replace(
                entry,
                text=safe_text,
                why=safe_why,
                how_to_apply=safe_how,
                metadata=(
                    metadata if isinstance(metadata, dict) else {}),
                review_state=MemoryReviewState.ACTIVE,
                lifecycle_status=StateObjectStatus.ACTIVE,
            ), expected_revision=expected_revision)
        return None

    def set_sensitivity(
        self,
        entry_id: str,
        sensitivity: AssetSensitivity | str,
        *,
        scope: Optional[MemoryScope | str] = None,
        expected_revision: Optional[int] = None,
    ) -> Optional[MemoryEntry]:
        normalized = AssetSensitivity(sensitivity)
        selected = (
            (coerce_memory_scope(scope),)
            if scope is not None else MEMORY_SCOPE_ORDER)
        for current_scope in selected:
            entry = next(
                (item for item in self._load_scope(current_scope)
                 if item.id == entry_id),
                None,
            )
            if entry is None:
                continue
            asset = (
                replace(entry.asset, sensitivity=normalized)
                if entry.asset is not None else None
            )
            metadata = self._sanitize_metadata({
                **dict(entry.metadata),
                "sensitivity": normalized.value,
            })
            return self._replace_entry(replace(
                entry,
                asset=asset,
                metadata=metadata if isinstance(metadata, dict) else {},
            ), expected_revision=expected_revision)
        return None

    def revalidate_entry(
        self,
        entry_id: str,
        *,
        scope: Optional[MemoryScope | str] = None,
        context: object | None = None,
    ) -> object | None:
        from .memory_revalidation import (
            MemoryValidationContext,
            MemoryRevalidationStatus,
            build_memory_validation_context,
            revalidate_memory_entry,
        )

        selected = (
            (coerce_memory_scope(scope),)
            if scope is not None else MEMORY_SCOPE_ORDER
        )
        target = str(entry_id or "").strip()
        for current_scope in selected:
            entry = next(
                (item for item in self._load_scope(current_scope)
                 if item.id == target),
                None,
            )
            if entry is None:
                continue
            validation_context = (
                context
                if isinstance(context, MemoryValidationContext)
                else build_memory_validation_context(self.workspace_root)
            )
            if not isinstance(validation_context, MemoryValidationContext):
                return None
            report = revalidate_memory_entry(entry, validation_context)
            metadata = {
                **dict(entry.metadata),
                "last_revalidation": report.to_dict(),
            }
            if report.status is MemoryRevalidationStatus.STALE:
                confidence = max(0.0, entry.confidence - 0.15)
                review_state = MemoryReviewState.NEEDS_REVIEW
            else:
                confidence = entry.confidence
                review_state = MemoryReviewState(entry.review_state)
            from datetime import datetime
            self._replace_entry(replace(
                entry,
                metadata=metadata,
                confidence=confidence,
                review_state=review_state,
                last_verified_at=(
                    datetime.now().astimezone().isoformat(
                        timespec="seconds")
                    if report.status is MemoryRevalidationStatus.FRESH
                    else entry.last_verified_at
                ),
            ))
            return report
        return None

    def set_pinned(
        self,
        entry_id: str,
        pinned: bool = True,
        *,
        scope: Optional[MemoryScope | str] = None,
        expected_revision: Optional[int] = None,
    ) -> Optional[MemoryEntry]:
        """Pin/unpin a memory; pinned entries rank first in retrieval."""
        target = str(entry_id).strip()
        if not target:
            return None
        selected = (
            (coerce_memory_scope(scope),)
            if scope is not None else MEMORY_SCOPE_ORDER)
        for current_scope in selected:
            entry = next(
                (item for item in self._load_scope(current_scope)
                 if item.id == target),
                None,
            )
            if entry is None:
                continue
            updated_at = datetime.now().astimezone().isoformat(
                timespec="seconds")
            return self._replace_entry(MemoryEntry(
                id=entry.id,
                text=entry.text,
                created_at=entry.created_at,
                scope=entry.scope,
                kind=entry.kind,
                source=entry.source,
                tags=entry.tags,
                updated_at=updated_at,
                metadata=entry.metadata,
                pinned=bool(pinned),
                memory_type=entry.memory_type,
                topic=entry.topic,
                why=entry.why,
                how_to_apply=entry.how_to_apply,
                revision=entry.revision,
                writer_id=entry.writer_id,
                memory_class=entry.memory_class,
                last_verified_at=entry.last_verified_at,
                last_used_at=entry.last_used_at,
                use_count=entry.use_count,
                success_count=entry.success_count,
                failure_count=entry.failure_count,
                last_outcome=entry.last_outcome,
                confidence=entry.confidence,
                applicability=entry.applicability,
                source_event_id=entry.source_event_id,
                conflict_ids=entry.conflict_ids,
                supersedes=entry.supersedes,
                review_state=entry.review_state,
                lifecycle_status=entry.lifecycle_status,
                asset=entry.asset,
            ), expected_revision=expected_revision)
        return None

    def pin(
        self,
        entry_id: str,
        *,
        scope: Optional[MemoryScope | str] = None,
        expected_revision: Optional[int] = None,
    ) -> Optional[MemoryEntry]:
        return self.set_pinned(
            entry_id, True, scope=scope,
            expected_revision=expected_revision)

    def unpin(
        self,
        entry_id: str,
        *,
        scope: Optional[MemoryScope | str] = None,
        expected_revision: Optional[int] = None,
    ) -> Optional[MemoryEntry]:
        return self.set_pinned(
            entry_id, False, scope=scope,
            expected_revision=expected_revision)

    def search(
        self,
        query: str,
        *,
        limit: int = 8,
        scopes: Optional[Iterable[MemoryScope | str]] = None,
        origins: Iterable[MemoryOrigin | str] = (),
        stability_layers: Iterable[MemoryStabilityLayer | str] = (),
        memory_types: Iterable[MemoryType | str] = (),
        principal_id: str = "",
        tenant_id: str = "",
        organization_id: str = "",
        project_id: str = "",
        session_id: str = "",
        task_id: str = "",
        workspace_id: str = "",
        agent_id: str = "",
        execution_id: str = "",
        allowed_entry_ids: Iterable[str] | None = None,
        now: float | None = None,
        as_of: Optional[str | float] = None,
        memory_access: MemoryAccessGrant | None = None,
        use_metadata_index: bool = True,
    ) -> tuple[MemoryEntry, ...]:
        return tuple(
            hit.entry for hit in self.search_explained(
                query,
                limit=limit,
                scopes=scopes,
                origins=origins,
                stability_layers=stability_layers,
                memory_types=memory_types,
                principal_id=principal_id,
                tenant_id=tenant_id,
                organization_id=organization_id,
                project_id=project_id,
                session_id=session_id,
                task_id=task_id,
                workspace_id=workspace_id,
                agent_id=agent_id,
                execution_id=execution_id,
                allowed_entry_ids=allowed_entry_ids,
                now=now,
                as_of=as_of,
                memory_access=memory_access,
                use_metadata_index=use_metadata_index,
            )
        )

    def search_explained(
        self,
        query: str,
        *,
        limit: int = 8,
        scopes: Optional[Iterable[MemoryScope | str]] = None,
        origins: Iterable[MemoryOrigin | str] = (),
        stability_layers: Iterable[MemoryStabilityLayer | str] = (),
        memory_types: Iterable[MemoryType | str] = (),
        principal_id: str = "",
        tenant_id: str = "",
        organization_id: str = "",
        project_id: str = "",
        session_id: str = "",
        task_id: str = "",
        workspace_id: str = "",
        agent_id: str = "",
        execution_id: str = "",
        allowed_entry_ids: Iterable[str] | None = None,
        now: float | None = None,
        as_of: Optional[str | float] = None,
        memory_access: MemoryAccessGrant | None = None,
        use_metadata_index: bool = True,
    ) -> tuple[MemorySearchHit, ...]:
        """Return ranked memory with an explicit score breakdown."""
        selected_scopes = self._coerce_scopes(scopes)
        raw_origins = tuple(
            coerce_memory_origin(item) for item in origins)
        raw_layers = tuple(
            coerce_memory_stability_layer(item) for item in stability_layers)
        raw_types = tuple(coerce_memory_type(item) for item in memory_types)
        identity_filter = any((
            principal_id, tenant_id, organization_id, project_id,
            session_id, task_id,
        ))
        index_list = (
            getattr(self.metadata_index, "list", None)
            if use_metadata_index else None
        )
        if callable(index_list):
            try:
                entries = tuple(index_list(
                    scopes=selected_scopes,
                    origins=raw_origins,
                    stability_layers=raw_layers,
                    tenant_id=tenant_id,
                    principal_id=(
                        principal_id
                        if principal_id and principal_id != "local"
                        else ""
                    ),
                    organization_id=organization_id,
                    project_id=(
                        project_id
                        if MemoryScope.SESSION not in selected_scopes
                        else ""
                    ),
                    session_id=session_id,
                    limit=1_000_000,
                ))
            except Exception:
                entries = self.list(limit=0, scopes=selected_scopes)
        else:
            entries = self.list(limit=0, scopes=selected_scopes)
        entries = tuple(
            entry for entry in entries
            if not self._is_tombstoned(entry)
            and entry.review_state is not MemoryReviewState.QUARANTINED
            and (
                not raw_types
                or coerce_memory_type(entry.memory_type) in raw_types
            )
            and search_entry_allowed(
                entry,
                as_of=(parse_memory_timestamp(as_of) if as_of is not None else None),
                identity_filter=identity_filter,
                principal_id=principal_id,
                tenant_id=tenant_id,
                organization_id=organization_id,
                project_id=project_id,
                session_id=session_id,
                task_id=task_id,
            )
            and (
                memory_access is None
                or memory_access.allows(
                    memory_id=entry.id, scope=entry.scope_value,
                    memory_type=entry.memory_type_value,
                    sensitivity=entry.sensitivity_value,
                    metadata=entry.metadata,
                )
            )
        )
        if allowed_entry_ids is not None:
            allowed = frozenset(str(item) for item in allowed_entry_ids)
            entries = tuple(
                entry for entry in entries if entry.id in allowed)
        if self.revalidate_on_search:
            entries = self._revalidate_search_entries(entries)
        adapters = self.retrieval_adapters
        bm25_scores = adapter_scores(adapters.bm25, query, entries)
        vector_scores = adapter_scores(adapters.vector, query, entries)
        relation_scores = adapter_scores(
            adapters.relation, query, entries)
        rrf_scores = reciprocal_rank_fusion(
            (bm25_scores, vector_scores, relation_scores))
        ranked: list[MemorySearchHit] = []
        for entry in entries:
            score = score_memory_entry(
                entry,
                query=query,
                bm25_score=bm25_scores.get(entry.id, 0.0),
                vector_score=vector_scores.get(entry.id, 0.0),
                relation_score=relation_scores.get(entry.id, 0.0),
                rrf_score=rrf_scores.get(entry.id, 0.0),
                now=now,
            )
            if query:
                relevance = (
                    score.lexical_score
                    + score.bm25_score
                    + score.vector_score
                    + score.relation_score
                )
                if relevance <= 0:
                    continue
            ranked.append(MemorySearchHit(entry=entry, score=score))
        ranked.sort(
            key=lambda hit: (
                hit.score.final_score,
                hit.entry.updated_at,
            ),
            reverse=True,
        )
        limited = ranked
        if limit > 0:
            limited = limited[:limit]
        self.record_catalog_access(
            (hit.entry for hit in limited),
            principal_id=principal_id,
            workspace_id=workspace_id,
            agent_id=agent_id,
            task_id=task_id,
            execution_id=execution_id,
        )
        return tuple(limited)

    def _revalidate_search_entries(
        self,
        entries: tuple[MemoryEntry, ...],
    ) -> tuple[MemoryEntry, ...]:
        validation_entries = tuple(
            entry for entry in entries
            if any(key in entry.metadata for key in (
                "validated_git_revision",
                "validated_files",
                "validated_symbols",
                "validated_dependency_lock_digest",
            ))
        )
        if not validation_entries:
            return entries
        try:
            from .memory_revalidation import (
                MemoryRevalidationStatus,
                build_memory_validation_context,
                revalidate_memory_entry,
            )

            context = build_memory_validation_context(self.workspace_root)
        except Exception:
            return entries
        updated_by_id: dict[str, MemoryEntry] = {}
        for entry in validation_entries:
            try:
                report = revalidate_memory_entry(entry, context)
            except Exception:
                continue
            if report.status is not MemoryRevalidationStatus.STALE:
                continue
            updated = replace(
                entry,
                review_state=MemoryReviewState.NEEDS_REVIEW,
                confidence=max(0.0, entry.confidence - 0.15),
                metadata={
                    **dict(entry.metadata),
                    "last_revalidation": report.to_dict(),
                },
            )
            try:
                updated = self._replace_entry(updated)
                updated_by_id[updated.id] = updated
            except Exception:
                continue
        return tuple(
            updated_by_id.get(entry.id, entry) for entry in entries)

    def _write_scope(self, path: Path, entries: Iterable[MemoryEntry]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".tmp")
        try:
            temp.write_text(
                "".join(
                    json.dumps(
                        entry.as_record(), ensure_ascii=False, sort_keys=True)
                    + "\n"
                    for entry in entries
                ),
                encoding="utf-8",
            )
            temp.replace(path)
        finally:
            try:
                temp.unlink()
            except OSError:
                pass

    def _compact_if_needed(self, scope: MemoryScope) -> None:
        path = self.scope_path(scope)
        if path is None or not self._safe_scope_path(scope, path):
            return
        try:
            count = sum(
                1 for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            )
        except OSError:
            return
        if count <= MAX_ENTRIES:
            return
        original = self.list(limit=0, scopes=(scope,))
        entries = self._bounded_entries(original)
        self._write_scope(path, entries)
        retained = {entry.id for entry in entries}
        for entry in original:
            if entry.id not in retained:
                self._delete_index_entry(entry.id)

    @staticmethod
    def _bounded_entries(entries: Iterable[MemoryEntry]) -> List[MemoryEntry]:
        """Keep pinned entries while enforcing the per-scope record bound."""
        items = list(entries)
        pinned = [item for item in items if item.pinned]
        unpinned = [item for item in items if not item.pinned]
        if len(pinned) >= MAX_ENTRIES:
            selected = pinned[-MAX_ENTRIES:]
        else:
            selected = pinned + unpinned[-(MAX_ENTRIES - len(pinned)):]
        selected.sort(key=lambda item: (item.created_at, item.id))
        return selected

    def _safe_generated_path(self, path: Path, *, root: Path) -> bool:
        """Reject path traversal and symlink components for generated views."""
        try:
            root = Path(root).resolve()
            resolved = path.resolve(strict=False)
            if resolved != root and root not in resolved.parents:
                return False
            current = path
            while current != root and root in current.parents:
                if current.is_symlink():
                    return False
                current = current.parent
        except (OSError, RuntimeError, ValueError):
            return False
        return True

    def _atomic_write_text(
        self, path: Path, content: str, *, root: Path,
    ) -> None:
        if not self._safe_generated_path(path, root=root):
            raise OSError(f"记忆视图路径不安全或为符号链接: {path}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex[:8]}")
        try:
            temp.write_text(content, encoding="utf-8")
            temp.replace(path)
        finally:
            try:
                temp.unlink()
            except OSError:
                pass
