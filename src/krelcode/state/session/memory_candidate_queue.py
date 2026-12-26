"""Crash-safe persistence and conflict reconciliation for Memory candidates."""

from __future__ import annotations

from krelcode.core.layout import WorkspaceLayout
import json
import re
import threading
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Iterable, List, Mapping, Optional, Sequence

from krelcode.core.redact import SecretRedactor
from krelcode.core.file_lock import InterProcessFileLock
from .memory_candidate_models import (
    MAX_CANDIDATES,
    MAX_CANDIDATE_CHARS,
    MAX_EVIDENCE_CHARS,
    EVIDENCE_CONFIDENCE_BOOST,
    MemoryCandidate,
    MemoryCandidateDraft,
    MemoryConflictDecision,
    MemoryCandidateStatus,
    MemoryCandidateTrigger,
    MemoryEvidence,
    MemorySemanticMergeSuggestion,
    _meaningful_candidate_text,
    _now,
    _project_id,
)
from .memory_utils import (
    memory_digest,
    memory_texts_conflict,
    normalize_memory_text,
    sanitize_memory_text,
)


class MemoryCandidateRevisionConflict(RuntimeError):
    """Raised when a stale candidate queue revision is used for a write."""


class MemoryCandidateQueue:
    """Crash-safe, bounded project-local candidate queue."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        path: Optional[Path] = None,
        redactor: Optional[SecretRedactor] = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.path = Path(path) if path is not None else (
            _layout(self.workspace_root).memory_candidates)
        self.project_id = _project_id(self.workspace_root)
        self.redactor = redactor
        self.writer_id = f"candidate-{uuid.uuid4().hex[:12]}"
        self._lock = threading.RLock()

    @property
    def revision_path(self) -> Path:
        return self.path.with_suffix(self.path.suffix + ".revision")

    def revision(self) -> int:
        try:
            return max(0, int(self.revision_path.read_text(
                encoding="utf-8").strip()))
        except (OSError, ValueError):
            return 0

    def _assert_revision(self, expected: Optional[int]) -> int:
        current = self.revision()
        if expected is not None and int(expected) != current:
            raise MemoryCandidateRevisionConflict(
                f"candidate revision conflict: expected {expected}, actual {current}")
        return current

    def _set_revision(self, revision: int) -> None:
        self.revision_path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.revision_path.with_name(
            f".{self.revision_path.name}.tmp-{uuid.uuid4().hex[:8]}")
        try:
            temp.write_text(f"{max(0, int(revision))}\n", encoding="utf-8")
            temp.replace(self.revision_path)
        finally:
            try:
                temp.unlink()
            except OSError:
                pass

    def _file_lock(self) -> InterProcessFileLock:
        return InterProcessFileLock(self.path.with_name(self.path.name + ".lock"))

    def _sanitize_text(self, value: str, limit: int) -> str:
        raw = " ".join(str(value).split())
        if not raw:
            return ""
        return sanitize_memory_text(
            raw, redactor=self.redactor, max_chars=limit)

    def _sanitize_evidence(self, evidence: MemoryEvidence) -> MemoryEvidence:
        return MemoryEvidence(
            kind=self._sanitize_text(evidence.kind, 80) or "observation",
            turn_id=self._sanitize_text(evidence.turn_id, 160),
            session_id=self._sanitize_text(evidence.session_id, 160),
            excerpt=self._sanitize_text(evidence.excerpt, MAX_EVIDENCE_CHARS),
            tool_name=self._sanitize_text(evidence.tool_name, 120),
            command=self._sanitize_text(evidence.command, MAX_EVIDENCE_CHARS),
            exit_code=evidence.exit_code,
            reliability=evidence.reliability,
            created_at=evidence.created_at,
        )

    def _candidate_from_record(
        self,
        payload: Mapping[str, object],
    ) -> Optional[MemoryCandidate]:
        if str(payload.get("project_id") or "") != self.project_id:
            return None
        try:
            text = self._sanitize_text(str(payload.get("text") or ""), MAX_CANDIDATE_CHARS)
            if not text or not _meaningful_candidate_text(text):
                return None
            raw_evidence = payload.get("evidence")
            evidence = []
            if isinstance(raw_evidence, list):
                for item in raw_evidence[:64]:
                    if isinstance(item, dict):
                        evidence.append(self._sanitize_evidence(
                            MemoryEvidence.from_record(item)))
            raw_conflicts = payload.get("conflict_ids")
            conflicts = (
                tuple(str(item) for item in raw_conflicts if str(item).strip())
                if isinstance(raw_conflicts, list) else ()
            )
            confidence = float(str(payload.get("confidence") or 0.0))
            return MemoryCandidate(
                id=str(payload.get("id") or f"memcand-{uuid.uuid4().hex[:12]}"),
                text=text,
                trigger=str(payload.get("trigger") or MemoryCandidateTrigger.EXPLICIT_REMEMBER.value),
                confidence=confidence,
                digest=memory_digest(text),
                project_id=self.project_id,
                created_at=str(payload.get("created_at") or _now()),
                updated_at=str(payload.get("updated_at") or ""),
                status=str(payload.get("status") or MemoryCandidateStatus.PENDING.value),
                topic=str(payload.get("topic") or "general"),
                memory_type=str(payload.get("memory_type") or "reference"),
                why=str(payload.get("why") or ""),
                how_to_apply=str(payload.get("how_to_apply") or ""),
                memory_class=str(
                    payload.get("memory_class") or "semantic"),
                applicability=str(payload.get("applicability") or ""),
                outcome=str(payload.get("outcome") or ""),
                source_event_id=str(payload.get("source_event_id") or ""),
                conflict_decision=str(
                    payload.get("conflict_decision") or "review"),
                conflict_reason=str(payload.get("conflict_reason") or ""),
                evidence=tuple(evidence),
                conflict_ids=conflicts,
                existing_memory_id=str(payload.get("existing_memory_id") or ""),
            )
        except (TypeError, ValueError):
            return None

    def _load(self) -> list[MemoryCandidate]:
        if not self.path.is_file():
            return []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        latest: dict[str, MemoryCandidate] = {}
        for line in lines:
            try:
                payload = json.loads(line)
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            candidate = self._candidate_from_record(payload)
            if candidate is not None:
                latest[candidate.id] = candidate
        records = list(latest.values())
        records.sort(key=lambda item: (item.created_at, item.id))
        return records[-MAX_CANDIDATES:]

    def _write(self, candidates: Iterable[MemoryCandidate]) -> None:
        records = list(candidates)[-MAX_CANDIDATES:]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + ".tmp")
        try:
            temp.write_text(
                "".join(
                    json.dumps(
                        item.as_record(), ensure_ascii=False, sort_keys=True)
                    + "\n"
                    for item in records
                ),
                encoding="utf-8",
            )
            temp.replace(self.path)
        finally:
            try:
                temp.unlink()
            except OSError:
                pass

    def list(
        self,
        *,
        status: Optional[MemoryCandidateStatus | str] = None,
        limit: int = 50,
    ) -> tuple[MemoryCandidate, ...]:
        selected = MemoryCandidateStatus(status) if status is not None else None
        with self._lock:
            records = self._load()
        if selected is not None:
            records = [item for item in records if item.status is selected]
        if limit > 0:
            records = records[-limit:]
        return tuple(records)

    def get(self, candidate_id: str) -> Optional[MemoryCandidate]:
        target = str(candidate_id).strip()
        return next((item for item in self.list(limit=0) if item.id == target), None)

    def pending_count(self) -> int:
        return len(self.list(status=MemoryCandidateStatus.PENDING, limit=0))

    def semantic_merge_suggestions(
        self,
        *,
        threshold: float = 0.82,
        limit: int = 20,
    ) -> tuple[MemorySemanticMergeSuggestion, ...]:
        """Generate reviewable merge suggestions without mutating candidates."""
        minimum = max(0.0, min(float(threshold), 1.0))
        records = self.list(
            status=MemoryCandidateStatus.PENDING, limit=0)
        suggestions: list[MemorySemanticMergeSuggestion] = []
        for index, first in enumerate(records):
            first_tokens = _memory_tokens(first.text)
            for second in records[index + 1:]:
                if first.digest == second.digest:
                    continue
                second_tokens = _memory_tokens(second.text)
                union = first_tokens | second_tokens
                if not union:
                    continue
                similarity = len(first_tokens & second_tokens) / len(union)
                if similarity < minimum:
                    continue
                representative = max(
                    (first, second),
                    key=lambda item: (
                        item.independent_evidence_count,
                        item.source_reliability_score,
                        len(item.text),
                    ),
                )
                suggestions.append(MemorySemanticMergeSuggestion(
                    suggestion_id="",
                    candidate_ids=(first.id, second.id),
                    similarity=similarity,
                    proposed_text=representative.text,
                    reasons=(
                        "high normalized token overlap",
                        f"similarity={similarity:.3f}",
                        "review_required",
                    ),
                ))
        suggestions.sort(
            key=lambda item: item.similarity, reverse=True)
        return tuple(suggestions[:max(1, int(limit))])

    def merge(
        self,
        draft: MemoryCandidateDraft,
        *,
        expected_revision: Optional[int] = None,
    ) -> tuple[Optional[MemoryCandidate], bool]:
        text = self._sanitize_text(draft.text, MAX_CANDIDATE_CHARS)
        if not text or not _meaningful_candidate_text(text):
            return None, False
        why = self._sanitize_text(draft.why, 600)
        how_to_apply = self._sanitize_text(draft.how_to_apply, 600)
        evidence_items: list[MemoryEvidence] = []
        for item in draft.evidence:
            safe_item = self._sanitize_evidence(item)
            if safe_item.excerpt or safe_item.command:
                evidence_items.append(safe_item)
        evidence = tuple(evidence_items)
        digest = memory_digest(text)
        now = _now()
        with self._lock, self._file_lock():
            current_revision = self._assert_revision(expected_revision)
            records = self._load()
            existing = next(
                (item for item in reversed(records) if item.digest == digest),
                None,
            )
            if existing is None:
                candidate = MemoryCandidate(
                    id=f"memcand-{uuid.uuid4().hex[:12]}",
                    text=text,
                    trigger=draft.trigger,
                    confidence=draft.confidence,
                    digest=digest,
                    project_id=self.project_id,
                    created_at=now,
                    updated_at=now,
                    topic=draft.topic,
                    memory_type=draft.memory_type,
                    why=why,
                    how_to_apply=how_to_apply,
                    memory_class=draft.memory_class,
                    applicability=draft.applicability,
                    outcome=draft.outcome,
                    source_event_id=draft.source_event_id,
                    evidence=evidence,
                )
                records.append(candidate)
                records = self._reconcile_conflicts(records)
                candidate = next(item for item in records if item.id == candidate.id)
                self._write(records)
                self._set_revision(current_revision + 1)
                return candidate, True

            identities = {item.identity for item in existing.evidence}
            new_evidence = [item for item in evidence if item.identity not in identities]
            rejected = existing.status is MemoryCandidateStatus.REJECTED
            reopen = rejected and draft.trigger is MemoryCandidateTrigger.EXPLICIT_REMEMBER
            if rejected and not reopen:
                return existing, False
            combined_evidence = (*existing.evidence, *new_evidence)
            unique_weights: dict[str, float] = {}
            for item in combined_evidence:
                unique_weights[item.independence_key] = max(
                    unique_weights.get(item.independence_key, 0.0),
                    item.source_weight,
                )
            evidence_confidence = min(
                0.99,
                0.5 + sum(unique_weights.values()) * 0.17,
            )
            confidence = max(
                existing.confidence,
                draft.confidence,
                evidence_confidence if new_evidence else 0.0,
            )
            status = (
                MemoryCandidateStatus.PENDING
                if reopen else existing.status
            )
            updated = replace(
                existing,
                text=text,
                confidence=confidence,
                evidence=combined_evidence,
                status=status,
                trigger=draft.trigger if reopen else existing.trigger,
                topic=draft.topic or existing.topic,
                memory_type=draft.memory_type,
                why=why or existing.why,
                how_to_apply=how_to_apply or existing.how_to_apply,
                memory_class=draft.memory_class or existing.memory_class,
                applicability=draft.applicability or existing.applicability,
                outcome=draft.outcome or existing.outcome,
                source_event_id=(
                    draft.source_event_id or existing.source_event_id),
                updated_at=now,
            )
            records = [updated if item.id == existing.id else item for item in records]
            records = self._reconcile_conflicts(records)
            updated = next(item for item in records if item.id == existing.id)
            self._write(records)
            self._set_revision(current_revision + 1)
            return updated, False

    def _reconcile_conflicts(
        self,
        records: Sequence[MemoryCandidate],
    ) -> List[MemoryCandidate]:
        conflicts: dict[str, set[str]] = {
            item.id: set(item.conflict_ids)
            for item in records
            if item.status is not MemoryCandidateStatus.REJECTED
        }
        decisions: dict[str, MemoryConflictDecision] = {}
        reasons: dict[str, str] = {}
        active = [
            item for item in records
            if item.status is not MemoryCandidateStatus.REJECTED
        ]
        candidate_ids = {item.id for item in records}
        for index, first in enumerate(active):
            for second in active[index + 1:]:
                conflicting = memory_texts_conflict(first.text, second.text)
                if (
                    first.topic == second.topic == "test_command"
                    and first.digest != second.digest
                ):
                    conflicting = True
                if not conflicting:
                    continue
                conflicts[first.id].add(second.id)
                conflicts[second.id].add(first.id)
                first_decision, first_reason = decide_memory_conflict(
                    first, second)
                second_decision, second_reason = decide_memory_conflict(
                    second, first)
                for item_id, decision, reason in (
                    (first.id, first_decision, first_reason),
                    (second.id, second_decision, second_reason),
                ):
                    current = decisions.get(item_id, MemoryConflictDecision.REVIEW)
                    if _conflict_priority(decision) > _conflict_priority(current):
                        decisions[item_id] = decision
                        reasons[item_id] = reason
        result: list[MemoryCandidate] = []
        for item in records:
            active_ids = conflicts.get(item.id)
            if active_ids is None:
                result.append(item)
                continue
            related = {
                candidate_id for candidate_id in active_ids
                if (
                    candidate_id not in candidate_ids
                    or any(candidate.id == candidate_id for candidate in active)
                )
            }
            result.append(replace(
                item,
                conflict_ids=tuple(sorted(related)),
                conflict_decision=decisions.get(
                    item.id, MemoryConflictDecision.REVIEW),
                conflict_reason=reasons.get(
                    item.id, "conflicting candidate memory"),
                updated_at=_now() if related != set(item.conflict_ids) else item.updated_at,
            ))
        return result

    def set_external_conflict_ids(
        self,
        candidate_id: str,
        conflict_ids: Iterable[str],
        *,
        expected_revision: Optional[int] = None,
    ) -> Optional[MemoryCandidate]:
        """Replace conflicts with permanent memory while retaining candidate ids."""
        target = str(candidate_id).strip()
        if not target:
            return None
        with self._lock, self._file_lock():
            current_revision = self._assert_revision(expected_revision)
            records = self._load()
            candidate = next((item for item in records if item.id == target), None)
            if candidate is None:
                return None
            candidate_ids = {item.id for item in records}
            internal = {
                item for item in candidate.conflict_ids if item in candidate_ids}
            external = {
                str(item).strip() for item in conflict_ids if str(item).strip()}
            merged = tuple(sorted(internal | external))
            if merged == candidate.conflict_ids:
                return candidate
            updated = replace(
                candidate,
                conflict_ids=merged,
                conflict_decision=MemoryConflictDecision.REVIEW,
                conflict_reason=(
                    "candidate conflicts with permanent memory"
                    if merged else ""),
                updated_at=_now(),
            )
            self._write([
                updated if item.id == target else item for item in records])
            self._set_revision(current_revision + 1)
            return updated

    def set_status(
        self,
        candidate_id: str,
        status: MemoryCandidateStatus | str,
        *,
        existing_memory_id: str = "",
        expected_revision: Optional[int] = None,
    ) -> Optional[MemoryCandidate]:
        target = str(candidate_id).strip()
        normalized = MemoryCandidateStatus(status)
        with self._lock, self._file_lock():
            current_revision = self._assert_revision(expected_revision)
            records = self._load()
            candidate = next((item for item in records if item.id == target), None)
            if candidate is None:
                return None
            updated = replace(
                candidate,
                status=normalized,
                existing_memory_id=existing_memory_id or candidate.existing_memory_id,
                updated_at=_now(),
            )
            records = [updated if item.id == target else item for item in records]
            records = self._reconcile_conflicts(records)
            self._write(records)
            self._set_revision(current_revision + 1)
            return next((item for item in records if item.id == target), None)


def decide_memory_conflict(
    candidate: MemoryCandidate,
    other: MemoryCandidate,
) -> tuple[MemoryConflictDecision, str]:
    if (
        candidate.applicability
        and other.applicability
        and candidate.applicability != other.applicability
    ):
        return (
            MemoryConflictDecision.KEEP_BOTH,
            "both memories have different explicit applicability scopes",
        )
    newest = max(
        (candidate, other),
        key=lambda item: (item.updated_at, item.created_at, item.id),
    )
    if newest.id == candidate.id:
        if candidate.trigger is MemoryCandidateTrigger.USER_CORRECTION:
            return (
                MemoryConflictDecision.SUPERSEDE,
                "newer user correction supersedes conflicting candidate",
            )
        if (
            candidate.source_reliability_score >= 0.85
            and candidate.independent_evidence_count
            > other.independent_evidence_count
        ):
            return (
                MemoryConflictDecision.SUPERSEDE,
                "candidate has stronger independent verified evidence",
            )
    if candidate.confidence < 0.35 and other.confidence < 0.35:
        return (
            MemoryConflictDecision.QUARANTINE,
            "both conflicting candidates have low confidence",
        )
    return (
        MemoryConflictDecision.REVIEW,
        "conflict requires source, revision or user review",
    )


def _memory_tokens(text: str) -> set[str]:
    return {
        token.casefold()
        for token in re.findall(
            r"[a-z0-9_.:/-]{2,}|[\u4e00-\u9fff]{2,}",
            normalize_memory_text(text),
        )
    }


def _conflict_priority(decision: MemoryConflictDecision) -> int:
    return {
        MemoryConflictDecision.KEEP_BOTH: 1,
        MemoryConflictDecision.SUPERSEDE: 2,
        MemoryConflictDecision.REVIEW: 3,
        MemoryConflictDecision.QUARANTINE: 4,
    }[MemoryConflictDecision(decision)]


__all__ = [
    "MemoryCandidateQueue",
    "MemoryCandidateRevisionConflict",
    "decide_memory_conflict",
]


def _layout(root: Path) -> WorkspaceLayout:
    return WorkspaceLayout.for_workspace(root)
