"""Validate code-dependent memories against repository evidence."""

from __future__ import annotations

import hashlib
import re
import subprocess
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from .memory_models import MemoryEntry, MemoryReviewState


class MemoryRevalidationStatus(str, Enum):
    FRESH = "fresh"
    STALE = "stale"
    UNVERIFIABLE = "unverifiable"


@dataclass(frozen=True)
class MemoryValidationContext:
    workspace_root: Path
    git_revision: str = ""
    dependency_lock_digest: str = ""
    dependency_lock_path: str = ""


@dataclass(frozen=True)
class MemoryRevalidationReport:
    memory_id: str
    status: MemoryRevalidationStatus | str
    checks: Mapping[str, object] = field(default_factory=dict)
    errors: tuple[str, ...] = ()
    checked_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "memory_id", str(self.memory_id or "").strip())
        object.__setattr__(
            self, "status", MemoryRevalidationStatus(self.status))
        object.__setattr__(
            self, "checks", MappingProxyType(dict(self.checks)))
        object.__setattr__(self, "errors", tuple(self.errors))

    def to_dict(self) -> dict[str, object]:
        return {
            "memory_id": self.memory_id,
            "status": MemoryRevalidationStatus(self.status).value,
            "checks": dict(self.checks),
            "errors": list(self.errors),
            "checked_at": self.checked_at,
        }


_PATH_RE = re.compile(
    r"(?<![\w:/])((?:\./)?(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+)"
)
_LOCK_FILES = (
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "Cargo.lock",
    "go.sum",
    "composer.lock",
)


def capture_memory_validation_context(
    workspace_root: Path,
    *,
    text: str = "",
    files: tuple[str, ...] = (),
    symbols: tuple[str, ...] = (),
) -> dict[str, object]:
    root = Path(workspace_root).resolve()
    git_revision = _git_revision(root)
    lock_path, lock_digest = _dependency_lock(root)
    file_values = tuple(dict.fromkeys((
        *files,
        *_paths_from_text(text),
    )))
    validated_files: dict[str, str] = {}
    for relative in file_values[:64]:
        path = (root / relative).resolve(strict=False)
        if root not in path.parents or not path.is_file():
            continue
        validated_files[relative] = _file_digest(path)
    return {
        "validated_git_revision": git_revision,
        "validated_dependency_lock_path": lock_path,
        "validated_dependency_lock_digest": lock_digest,
        "validated_files": validated_files,
        "validated_symbols": list(dict.fromkeys(symbols)),
        "validation_workspace_root": str(root),
    }


def build_memory_validation_context(
    workspace_root: Path,
) -> MemoryValidationContext:
    root = Path(workspace_root).resolve()
    lock_path, lock_digest = _dependency_lock(root)
    return MemoryValidationContext(
        workspace_root=root,
        git_revision=_git_revision(root),
        dependency_lock_digest=lock_digest,
        dependency_lock_path=lock_path,
    )


def revalidate_memory_entry(
    entry: MemoryEntry,
    context: MemoryValidationContext,
) -> MemoryRevalidationReport:
    metadata = dict(entry.metadata)
    checks: dict[str, object] = {}
    errors: list[str] = []
    checked = False
    expected_git = str(metadata.get("validated_git_revision") or "")
    if expected_git:
        checked = True
        matched = bool(
            context.git_revision and context.git_revision == expected_git)
        checks["git_revision"] = {
            "expected": expected_git,
            "actual": context.git_revision,
            "matched": matched,
        }
        if not matched:
            errors.append("git_revision_changed")
    expected_lock = str(
        metadata.get("validated_dependency_lock_digest") or "")
    if expected_lock:
        checked = True
        matched = expected_lock == context.dependency_lock_digest
        checks["dependency_lock"] = {
            "expected": expected_lock,
            "actual": context.dependency_lock_digest,
            "matched": matched,
        }
        if not matched:
            errors.append("dependency_lock_changed")
    raw_files = metadata.get("validated_files")
    if isinstance(raw_files, Mapping):
        for relative, expected_digest in raw_files.items():
            checked = True
            path = (context.workspace_root / str(relative)).resolve(
                strict=False)
            if (
                context.workspace_root not in path.parents
                or not path.is_file()
            ):
                checks[f"file:{relative}"] = {
                    "status": "missing",
                    "matched": False,
                }
                errors.append(f"file_missing:{relative}")
                continue
            actual = _file_digest(path)
            matched = actual == str(expected_digest or "")
            checks[f"file:{relative}"] = {
                "status": "fresh" if matched else "changed",
                "actual_digest": actual,
                "matched": matched,
            }
            if not matched:
                errors.append(f"file_changed:{relative}")
    raw_symbols = metadata.get("validated_symbols")
    if isinstance(raw_symbols, (list, tuple)):
        for raw in raw_symbols:
            value = str(raw or "")
            if "::" not in value:
                continue
            relative, symbol = value.split("::", 1)
            checked = True
            path = (context.workspace_root / relative).resolve(
                strict=False)
            try:
                present = (
                    context.workspace_root in path.parents
                    and path.is_file()
                    and symbol in path.read_text(encoding="utf-8")
                )
            except (OSError, UnicodeDecodeError):
                present = False
            checks[f"symbol:{value}"] = {"present": present}
            if not present:
                errors.append(f"symbol_missing:{value}")
    status = (
        MemoryRevalidationStatus.STALE
        if errors
        else MemoryRevalidationStatus.FRESH
        if checked
        else MemoryRevalidationStatus.UNVERIFIABLE
    )
    return MemoryRevalidationReport(
        memory_id=entry.id,
        status=status,
        checks=checks,
        errors=tuple(errors),
    )



def apply_memory_revalidation(
    entry: MemoryEntry,
    report: MemoryRevalidationReport,
    *,
    persist_unverifiable: bool = False,
) -> tuple[MemoryEntry, bool]:
    """Apply one report without repeatedly decaying stale confidence."""
    status = MemoryRevalidationStatus(report.status)
    metadata = {
        **dict(entry.metadata),
        "last_revalidation": report.to_dict(),
    }
    raw_previous = entry.metadata.get("last_revalidation")
    previous_status = (
        str(raw_previous.get("status") or "")
        if isinstance(raw_previous, Mapping) else ""
    )
    if status is MemoryRevalidationStatus.STALE:
        if entry.review_state is MemoryReviewState.NEEDS_REVIEW and previous_status == "stale":
            return entry, False
        updated = replace(
            entry,
            review_state=MemoryReviewState.NEEDS_REVIEW,
            confidence=(
                entry.confidence
                if entry.review_state is MemoryReviewState.NEEDS_REVIEW
                else max(0.0, entry.confidence - 0.15)
            ),
            metadata=metadata,
        )
        return updated, True
    if status is MemoryRevalidationStatus.FRESH:
        if entry.last_verified_at and previous_status == "fresh":
            return entry, False
        verified_at = datetime.now(timezone.utc).replace(microsecond=0)
        return replace(
            entry,
            last_verified_at=verified_at.isoformat(),
            metadata=metadata,
        ), True
    if not persist_unverifiable:
        return entry, False
    if previous_status == "unverifiable":
        return entry, False
    return replace(entry, metadata=metadata), True

def _paths_from_text(text: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(
        match.group(1)
        for match in _PATH_RE.finditer(str(text or ""))
        if not match.group(1).startswith(("http/", "https/"))
    ))[:64]


def _git_revision(root: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _dependency_lock(root: Path) -> tuple[str, str]:
    for name in _LOCK_FILES:
        path = root / name
        if path.is_file():
            return str(path), _file_digest(path)
    return "", ""


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


__all__ = [
    "apply_memory_revalidation",
    "MemoryRevalidationReport",
    "MemoryRevalidationStatus",
    "MemoryValidationContext",
    "build_memory_validation_context",
    "capture_memory_validation_context",
    "revalidate_memory_entry",
]
