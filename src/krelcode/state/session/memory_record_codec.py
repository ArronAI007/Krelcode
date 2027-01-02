"""Deserialize authoritative scoped memory records with bounded sanitization."""

from __future__ import annotations

import json
import shutil
import time
from collections import deque
from typing import Any
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Iterable, Mapping, Optional

from krelcode.contracts.asset import AssetEnvelope
from krelcode.contracts.state_objects import StateObjectStatus
from krelcode.core.redact import SecretRedactor
from .memory_base import MemoryStoreBase
from .memory_models import (
    MAX_TOPIC_CHARS,
    MAX_WHY_CHARS,
    MEMORY_SCOPE_ORDER,
    MemoryEntry,
    MemoryKind,
    MemoryReviewState,
    MemoryScope,
    MemoryType,
    coerce_memory_kind,
    coerce_memory_type,
)
from .memory_utils import (
    memory_injection_needs_review,
    memory_injection_scan,
    sanitize_memory_text,
)


@dataclass(frozen=True)
class MemoryIntegrityIssue:
    """One content-free corruption issue found at a JSONL line."""

    line_number: int
    error_code: str
    scope: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "line_number": self.line_number,
            "error_code": self.error_code,
            "scope": self.scope,
        }


@dataclass(frozen=True)
class MemoryIntegrityFileReport:
    """Integrity scan result for one authoritative memory JSONL file."""

    scope: str
    path: str
    scanned_lines: int
    valid_entries: int
    issues: tuple[MemoryIntegrityIssue, ...] = ()
    quarantine_path: str = ""

    @property
    def corrupted_lines(self) -> tuple[int, ...]:
        return tuple(issue.line_number for issue in self.issues)

    def to_dict(self) -> dict[str, object]:
        return {
            "scope": self.scope,
            "path": self.path,
            "scanned_lines": self.scanned_lines,
            "valid_entries": self.valid_entries,
            "corrupted_lines": list(self.corrupted_lines),
            "issues": [issue.to_dict() for issue in self.issues],
            "quarantine_path": self.quarantine_path,
        }


@dataclass(frozen=True)
class MemoryIntegrityReport:
    """Content-light integrity report across scoped memory files."""

    generated_at: float
    files: tuple[MemoryIntegrityFileReport, ...] = ()
    quarantine_paths: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not any(item.issues for item in self.files)

    @property
    def corrupted_lines(self) -> int:
        return sum(len(item.issues) for item in self.files)

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "generated_at": self.generated_at,
            "ok": self.ok,
            "corrupted_lines": self.corrupted_lines,
            "files": [item.to_dict() for item in self.files],
            "quarantine_paths": list(self.quarantine_paths),
        }


class MemoryStoreRecordMixin(MemoryStoreBase):
    def _configure_memory_ttl(
        self,
        ttl_seconds: float | None,
        ttl_days: float | None,
        ttl_downweight_factor: float | None,
    ) -> None:
        from .memory_time_utils import (
            DEFAULT_MEMORY_TTL_DOWNWEIGHT_FACTOR,
            DEFAULT_MEMORY_TTL_SECONDS,
        )
        resolved_seconds = (
            max(0.0, float(ttl_days)) * 86_400.0
            if ttl_days is not None
            else max(
                0.0,
                float(
                    DEFAULT_MEMORY_TTL_SECONDS
                    if ttl_seconds is None else ttl_seconds),
            )
        )
        resolved_factor = (
            DEFAULT_MEMORY_TTL_DOWNWEIGHT_FACTOR
            if ttl_downweight_factor is None
            else max(0.0, min(1.0, float(ttl_downweight_factor)))
        )
        self.ttl_seconds = resolved_seconds
        self.ttl_downweight_factor = resolved_factor
        self._retrieval_quality_samples = deque(maxlen=256)

    def _rank_memory_entries(
        self,
        entries: Iterable[MemoryEntry],
        *,
        query: str,
        now: float | None = None,
    ) -> list[Any]:
        from .memory_retrieval import rank_memory_entries
        return list(rank_memory_entries(
            tuple(entries),
            query=query,
            adapters=getattr(self, "retrieval_adapters"),
            now=now,
            ttl_seconds=self.ttl_seconds,
            ttl_downweight_factor=self.ttl_downweight_factor,
        ))

    def _record_retrieval_quality(
        self,
        query: str,
        hits: Iterable[object],
        *,
        now: float | None = None,
    ) -> None:
        items = tuple(hits)
        if not query.strip() or not items:
            return
        from .memory_recall_eval import memory_retrieval_quality_sample
        samples = self._retrieval_quality_samples
        if hasattr(samples, "append"):
            samples.append(memory_retrieval_quality_sample(query, items, now=now))

    def _parse_record(
        self,
        line: str,
        scope: MemoryScope,
        line_number: int,
    ) -> tuple[Optional[MemoryEntry], str]:
        if not line.strip():
            return None, ""
        try:
            payload = json.loads(line)
        except (ValueError, TypeError):
            return None, "invalid_json"
        if not isinstance(payload, dict):
            return None, "non_object"
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            return None, "missing_text"
        try:
            safe_text = self._sanitize(text)
        except ValueError:
            return None, "invalid_text"
        try:
            created_at = payload.get("created_at", "")
            raw_tags = payload.get("tags")
            tags = tuple(
                tag for raw in (
                    raw_tags if isinstance(raw_tags, list) else ())
                if (tag := self._sanitize_tag(raw))
            )
            raw_metadata = payload.get("metadata")
            sanitized_metadata = (
                self._sanitize_metadata(raw_metadata)
                if isinstance(raw_metadata, dict) else {}
            )
            metadata: Mapping[str, object] = (
                sanitized_metadata
                if isinstance(sanitized_metadata, Mapping) else {}
            )
            if scope is MemoryScope.PROJECT and not metadata.get("project_id"):
                metadata = {
                    **dict(metadata),
                    "project_id": str(self.workspace_root),
                }
            if (
                scope is MemoryScope.SESSION
                and self.session_id
                and not metadata.get("session_id")
            ):
                metadata = {
                    **dict(metadata),
                    "session_id": self.session_id,
                }
            raw_asset = payload.get("asset")
            asset = None
            if isinstance(raw_asset, Mapping):
                try:
                    asset = AssetEnvelope.from_dict(raw_asset)
                except (TypeError, ValueError, KeyError):
                    return None, "invalid_asset"
            kind = _kind(payload.get("kind"))
            memory_type = _memory_type(payload.get("memory_type"))
            why, how_to_apply = _structured_fields(
                payload, redactor=self.redactor)
            raw_conflicts = payload.get("conflict_ids")
            raw_supersedes = payload.get("supersedes")
            entry = MemoryEntry(
                id=str(payload.get("id") or (
                    f"legacy-{scope.value}-{line_number}")),
                text=safe_text,
                created_at=str(created_at),
                scope=scope,
                kind=kind,
                source=str(payload.get("source") or "manual"),
                tags=tags,
                updated_at=str(payload.get("updated_at") or created_at),
                metadata=metadata,
                pinned=bool(payload.get("pinned", False)),
                valid_from=str(payload.get("valid_from") or metadata.get("valid_from") or ""),
                valid_to=str(payload.get("valid_to") or metadata.get("valid_to") or ""),
                memory_type=memory_type,
                origin=str(
                    payload.get("origin")
                    or metadata.get("origin")
                    or "unspecified"),
                stability_layer=str(
                    payload.get("stability_layer")
                    or metadata.get("stability_layer")
                    or "unspecified"),
                topic=str(payload.get("topic") or "")[:MAX_TOPIC_CHARS],
                why=why,
                how_to_apply=how_to_apply,
                revision=max(1, int(payload.get("revision") or 1)),
                writer_id=str(payload.get("writer_id") or ""),
                memory_class=str(
                    payload.get("memory_class") or "semantic"),
                last_verified_at=str(
                    payload.get("last_verified_at") or ""),
                last_used_at=str(payload.get("last_used_at") or ""),
                use_count=max(0, int(payload.get("use_count") or 0)),
                success_count=max(
                    0, int(payload.get("success_count") or 0)),
                failure_count=max(
                    0, int(payload.get("failure_count") or 0)),
                last_outcome=str(payload.get("last_outcome") or ""),
                confidence=float(str(payload.get("confidence") or 0.5)),
                applicability=str(payload.get("applicability") or ""),
                source_event_id=str(
                    payload.get("source_event_id") or ""),
                conflict_ids=_strings(raw_conflicts),
                supersedes=_strings(raw_supersedes),
                review_state=str(
                    payload.get("review_state") or "active"),
                lifecycle_status=str(
                    payload.get("lifecycle_status")
                    or StateObjectStatus.ACTIVE.value),
                asset=asset,
            )
        except (TypeError, ValueError, KeyError, AttributeError):
            return None, "invalid_record"
        return entry, ""

    def _load_scope(
        self,
        scope: MemoryScope,
        *,
        include_tombstoned: bool = False,
    ) -> list[MemoryEntry]:
        path = self.scope_path(scope)
        if path is None:
            return list(self._session_entries)
        if not self._safe_scope_path(scope, path):
            return []
        if not path.is_file():
            return []
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            return []
        entries: list[MemoryEntry] = []
        for line_number, line in enumerate(lines):
            try:
                entry, _error = self._parse_record(line, scope, line_number)
            except Exception:
                entry = None
            if entry is None:
                continue
            if not include_tombstoned and self._is_tombstoned(entry):
                continue
            entries.append(entry)
        return entries

    def _scan_integrity_file(
        self,
        scope: MemoryScope,
        path: Path,
    ) -> MemoryIntegrityFileReport:
        if not path.is_file():
            return MemoryIntegrityFileReport(
                scope=scope.value, path=str(path),
                scanned_lines=0, valid_entries=0)
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            return MemoryIntegrityFileReport(
                scope=scope.value, path=str(path), scanned_lines=0,
                valid_entries=0,
                issues=(MemoryIntegrityIssue(
                    0, f"read_error:{type(exc).__name__}", scope.value),),
            )
        issues: list[MemoryIntegrityIssue] = []
        valid = 0
        for line_number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                entry, error = self._parse_record(line, scope, line_number - 1)
            except Exception as exc:
                entry, error = None, f"parse_error:{type(exc).__name__}"
            if error:
                issues.append(MemoryIntegrityIssue(
                    line_number, error, scope.value))
            elif entry is not None:
                valid += 1
        return MemoryIntegrityFileReport(
            scope=scope.value,
            path=str(path),
            scanned_lines=len(lines),
            valid_entries=valid,
            issues=tuple(issues),
        )

    def scan_integrity(
        self,
        *,
        scopes: Optional[Iterable[MemoryScope | str]] = None,
    ) -> MemoryIntegrityReport:
        selected = self._coerce_scopes(scopes)
        files: list[MemoryIntegrityFileReport] = []
        for scope in selected:
            path = self.scope_path(scope)
            if path is None:
                continue
            if not self._safe_scope_path(scope, path):
                files.append(MemoryIntegrityFileReport(
                    scope=scope.value, path=str(path), scanned_lines=0,
                    valid_entries=0,
                    issues=(MemoryIntegrityIssue(
                        0, "unsafe_scope_path", scope.value),),
                ))
                continue
            if path.is_file():
                files.append(self._scan_integrity_file(scope, path))
        return MemoryIntegrityReport(
            generated_at=time.time(), files=tuple(files))

    def _scope_for_memory_path(self, path: Path) -> MemoryScope:
        target = path.resolve(strict=False)
        for scope in MEMORY_SCOPE_ORDER:
            candidate = self.scope_path(scope)
            if candidate is not None and candidate.resolve(strict=False) == target:
                return scope
        return MemoryScope.PROJECT

    def _quarantine_corrupt_file(
        self,
        scope: MemoryScope,
        path: Path,
        *,
        reason: str = "rewrite",
    ) -> MemoryIntegrityFileReport:
        base_report = self._scan_integrity_file(scope, path)
        if not base_report.issues or not path.is_file():
            return base_report
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        quarantine_path = path.with_name(f"{path.name}.quarantined-{stamp}")
        suffix = 1
        while quarantine_path.exists():
            quarantine_path = path.with_name(
                f"{path.name}.quarantined-{stamp}-{suffix}")
            suffix += 1
        try:
            shutil.copy2(path, quarantine_path)
            try:
                quarantine_path.chmod(0o600)
            except OSError:
                pass
        except OSError:
            return replace(base_report, quarantine_path="")
        report = replace(base_report, quarantine_path=str(quarantine_path))
        self._last_integrity_quarantine = {
            "scope": scope.value,
            "file": str(path),
            "quarantine_path": str(quarantine_path),
            "reason": reason,
            "corrupted_lines": list(report.corrupted_lines),
            "error_codes": sorted({
                issue.error_code for issue in report.issues}),
            "at": datetime.now().isoformat(),
        }
        try:
            from .memory_context import record_memory_failure
            record_memory_failure(
                self,
                operation="governance",
                action="integrity_quarantined",
                error_type="MemoryIntegrityCorruption",
                memory_id=f"memory-file:{scope.value}",
                scope=scope.value,
                source="memory_integrity",
                reason=f"corrupted memory file quarantined before {reason}",
                metadata={
                    "file": str(path),
                    "quarantine_path": str(quarantine_path),
                    "corrupted_lines": list(report.corrupted_lines),
                    "error_codes": sorted({
                        issue.error_code for issue in report.issues}),
                    "valid_entries": report.valid_entries,
                    "reason": reason,
                },
            )
        except Exception:
            pass
        return report

    def _quarantine_before_rewrite(self, path: Path) -> None:
        if not path.is_file():
            return
        scope = self._scope_for_memory_path(path)
        try:
            self._quarantine_corrupt_file(scope, path, reason="rewrite")
        except OSError:
            return

    def quarantine_corrupt_files(
        self,
        *,
        scopes: Optional[Iterable[MemoryScope | str]] = None,
    ) -> MemoryIntegrityReport:
        selected = self._coerce_scopes(scopes)
        files: list[MemoryIntegrityFileReport] = []
        quarantine_paths: list[str] = []
        for scope in selected:
            path = self.scope_path(scope)
            if path is None or not path.is_file():
                continue
            if not self._safe_scope_path(scope, path):
                files.append(MemoryIntegrityFileReport(
                    scope=scope.value, path=str(path), scanned_lines=0,
                    valid_entries=0,
                    issues=(MemoryIntegrityIssue(
                        0, "unsafe_scope_path", scope.value),),
                ))
                continue
            report = self._quarantine_corrupt_file(scope, path)
            if report.quarantine_path:
                try:
                    self._write_scope(path, self._load_scope(scope), quarantine=False)
                except OSError:
                    pass
                quarantine_paths.append(report.quarantine_path)
            files.append(report)
        return MemoryIntegrityReport(
            generated_at=time.time(),
            files=tuple(files),
            quarantine_paths=tuple(quarantine_paths),
        )

    def integrity_metrics(self) -> dict[str, object]:
        report = self.scan_integrity()
        last = getattr(self, "_last_integrity_quarantine", None)
        return {
            "scanned_files": len(report.files),
            "valid_entries": sum(item.valid_entries for item in report.files),
            "corrupted_lines": report.corrupted_lines,
            "error_codes": sorted({
                issue.error_code
                for item in report.files for issue in item.issues
            }),
            "quarantine_paths": list(report.quarantine_paths),
            "last_quarantine": dict(last) if isinstance(last, Mapping) else {},
        }


def _guard_memory_injection(
    text: str,
    why: str,
    how: str,
    topic: str,
    metadata: object,
    review_state: MemoryReviewState | str,
) -> tuple[dict[str, object], MemoryReviewState | str]:
    injection = memory_injection_scan(text, why, how, topic)
    guarded = dict(metadata) if isinstance(metadata, Mapping) else {}
    guarded.update(injection)
    state = MemoryReviewState(review_state)
    if memory_injection_needs_review(injection) and state is MemoryReviewState.ACTIVE:
        state = MemoryReviewState.NEEDS_REVIEW
    return guarded, state


def _kind(value: object) -> MemoryKind:
    try:
        return coerce_memory_kind(
            value if isinstance(value, (MemoryKind, str)) else None)
    except ValueError:
        return MemoryKind.NOTE


def _memory_type(value: object) -> MemoryType:
    try:
        normalized = (
            value if isinstance(value, (MemoryType, str))
            else MemoryType.REFERENCE
        )
        return coerce_memory_type(normalized)
    except ValueError:
        return MemoryType.REFERENCE


def _structured_fields(
    payload: Mapping[str, object],
    *,
    redactor: SecretRedactor | None,
) -> tuple[str, str]:
    values: list[str] = []
    for key in ("why", "how_to_apply"):
        raw = payload.get(key)
        if isinstance(raw, str) and raw.strip():
            values.append(sanitize_memory_text(
                raw,
                redactor=redactor,
                max_chars=MAX_WHY_CHARS,
            ))
        else:
            values.append("")
    return values[0], values[1]


def _strings(value: object) -> tuple[str, ...]:
    return tuple(
        str(item) for item in (value if isinstance(value, list) else ()))


__all__ = [
    "MemoryIntegrityFileReport",
    "MemoryIntegrityIssue",
    "MemoryIntegrityReport",
    "MemoryStoreRecordMixin",
]
