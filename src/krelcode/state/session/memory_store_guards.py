"""Small write gates shared by the split memory-store mixins."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Iterable

from .memory_models import (
    _SAFE_SESSION_ID_RE,
    MemoryEntry,
    MemoryScope,
)
from .memory_tombstones import (
    LocalMemoryTombstoneRegistry,
    MemoryTombstoneBlocked,
)


def memory_is_tombstoned(
    registry: LocalMemoryTombstoneRegistry | None,
    entry: MemoryEntry,
) -> bool:
    if registry is None:
        return False
    return bool(registry.find_blocking(entry))


def assert_memory_writable(
    registry: LocalMemoryTombstoneRegistry | None,
    entry: MemoryEntry,
) -> None:
    if registry is None:
        return
    blocking = registry.find_blocking(entry)
    if blocking:
        raise MemoryTombstoneBlocked(
            entry.id,
            scope=entry.scope_value,
            tombstone_ids=tuple(item.tombstone_id for item in blocking),
        )


def copy_filtered_memory_file(
    metadata_index: object,
    registry: LocalMemoryTombstoneRegistry | None,
    source: Path,
    target: Path,
) -> None:
    """Copy a session memory file while omitting persisted deletions."""
    entries_from_file = getattr(metadata_index, "_entries_from_files", None)
    if not callable(entries_from_file):
        shutil.copyfile(source, target)
        return
    entries: Iterable[MemoryEntry] = entries_from_file(
        (source,),
        tombstone_registry=registry,
    )
    target.write_text(
        "".join(
            json.dumps(
                entry.as_record(),
                ensure_ascii=False,
                sort_keys=True,
            ) + "\n"
            for entry in entries
        ),
        encoding="utf-8",
    )


def copy_session_memory(
    store: object,
    source_session_id: str,
    target_session_id: str,
) -> bool:
    source = _SAFE_SESSION_ID_RE.sub(
        "_", str(source_session_id).strip())[:128]
    target = _SAFE_SESSION_ID_RE.sub(
        "_", str(target_session_id).strip())[:128]
    if not source or not target or source == target:
        return False
    project_path = Path(getattr(store, "project_path"))
    source_path = project_path.parent / "sessions" / f"{source}.jsonl"
    target_path = project_path.parent / "sessions" / f"{target}.jsonl"
    safe_path = getattr(store, "_safe_scope_path")
    if (
        not safe_path(MemoryScope.SESSION, source_path)
        or not safe_path(MemoryScope.SESSION, target_path)
    ):
        return False
    if not source_path.is_file():
        return False
    if target_path.exists():
        return True
    metadata_index = getattr(store, "metadata_index")
    registry = getattr(store, "tombstone_registry")
    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        copy_filtered_memory_file(
            metadata_index,
            registry,
            source_path,
            target_path,
        )
    except OSError:
        return False
    upsert_file = getattr(metadata_index, "upsert_file", None)
    if callable(upsert_file):
        try:
            upsert_file(target_path, tombstone_registry=registry)
        except Exception:
            pass
    return True


__all__ = [
    "assert_memory_writable",
    "copy_filtered_memory_file",
    "copy_session_memory",
    "memory_is_tombstoned",
]
