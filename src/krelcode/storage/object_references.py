"""Object reference counting and safe garbage-collection planning."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Callable, Mapping, Sequence

from ..contracts.state_objects import GarbageCollectionResult, ObjectReference


class LocalObjectReferenceRegistry:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._references: dict[str, ObjectReference] = {}
        self._load()

    def add(self, reference: ObjectReference) -> ObjectReference:
        with self._lock:
            reference_id = (
                reference.reference_id
                or (
                    f"{reference.source_object_id}->"
                    f"{reference.target_object_id}:{reference.reference_type}"
                )
            )
            stored = ObjectReference(
                reference_id=reference_id,
                source_object_id=reference.source_object_id,
                target_object_id=reference.target_object_id,
                reference_type=reference.reference_type,
                strong=reference.strong,
                created_by_task=reference.created_by_task,
                created_at=reference.created_at,
                metadata=dict(reference.metadata),
            )
            self._references[stored.reference_id] = stored
            self._save()
            return stored

    def remove(self, reference_id: str) -> bool:
        with self._lock:
            if self._references.pop(str(reference_id or ""), None) is None:
                return False
            self._save()
            return True

    def references_to(
        self,
        object_id: str,
        *,
        strong_only: bool = False,
    ) -> tuple[ObjectReference, ...]:
        with self._lock:
            return tuple(
                item for item in self._references.values()
                if item.target_object_id == object_id
                and (not strong_only or item.strong)
            )

    def strong_reference_count(self, object_id: str) -> int:
        return len(self.references_to(object_id, strong_only=True))

    def gc(
        self,
        candidates: Sequence[str],
        *,
        protected: Sequence[str] = (),
        collector: Callable[[str], bool],
        dry_run: bool = False,
    ) -> GarbageCollectionResult:
        protected_set = set(protected)
        candidate_ids = tuple(dict.fromkeys(
            str(item).strip() for item in candidates if str(item).strip()))
        protected_ids = tuple(
            item for item in candidate_ids
            if item in protected_set or self.strong_reference_count(item) > 0
        )
        collectable = tuple(
            item for item in candidate_ids if item not in protected_ids)
        collected: list[str] = []
        errors: list[str] = []
        if not dry_run:
            for object_id in collectable:
                try:
                    if collector(object_id):
                        collected.append(object_id)
                except Exception as exc:
                    errors.append(
                        f"{object_id}: {type(exc).__name__}: {exc}")
        return GarbageCollectionResult(
            candidate_ids=candidate_ids,
            collected_ids=tuple(collected),
            protected_ids=protected_ids,
            errors=tuple(errors),
        )

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError):
            return
        refs = raw.get("references") if isinstance(raw, Mapping) else None
        if not isinstance(refs, list):
            return
        for item in refs:
            if not isinstance(item, Mapping):
                continue
            try:
                ref = ObjectReference(
                    reference_id=str(item.get("reference_id") or ""),
                    source_object_id=str(
                        item.get("source_object_id") or ""),
                    target_object_id=str(
                        item.get("target_object_id") or ""),
                    reference_type=str(
                        item.get("reference_type") or ""),
                    strong=bool(item.get("strong", True)),
                    created_by_task=str(
                        item.get("created_by_task") or ""),
                    created_at=float(str(item.get("created_at") or 0.0)),
                    metadata=_mapping(item.get("metadata")),
                )
            except (TypeError, ValueError):
                continue
            self._references[ref.reference_id] = ref

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps({
            "version": 1,
            "references": [
                item.to_dict()
                for item in sorted(
                    self._references.values(),
                    key=lambda value: value.reference_id,
                )
            ],
        }, ensure_ascii=False, sort_keys=True, default=str) + "\n",
            encoding="utf-8")
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, self.path)


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


__all__ = ["LocalObjectReferenceRegistry"]
