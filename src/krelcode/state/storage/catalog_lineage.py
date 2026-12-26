"""Content-free, append-only catalog lineage across runtime object types."""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Mapping

from krelcode.contracts.catalog import CatalogLineageAction, CatalogLineageEvent
from krelcode.core.durable_files import fsync_directory

MAX_CATALOG_LINEAGE_RECORDS = 50_000


class LocalCatalogLineageStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()

    def append(
        self,
        action: CatalogLineageAction | str,
        *,
        subject_id: str,
        related_ids: tuple[str, ...] = (),
        tenant_id: str = "",
        project_id: str = "",
        workspace_id: str = "",
        agent_id: str = "",
        principal_id: str = "",
        task_id: str = "",
        execution_id: str = "",
        source: str = "",
        source_system: str = "",
        source_version: str = "",
        source_digest: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> CatalogLineageEvent:
        event = CatalogLineageEvent(
            event_id=f"catline-{uuid.uuid4().hex[:16]}",
            action=action,
            subject_id=subject_id,
            related_ids=related_ids,
            tenant_id=tenant_id,
            project_id=project_id,
            workspace_id=workspace_id,
            agent_id=agent_id,
            principal_id=principal_id,
            task_id=task_id,
            execution_id=execution_id,
            source=source,
            source_system=source_system,
            source_version=source_version,
            source_digest=source_digest,
            at=time.time(),
            metadata=metadata or {},
        )
        return self.append_event(event)

    def append_event(self, event: CatalogLineageEvent) -> CatalogLineageEvent:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(
                    event.to_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ) + "\n")
                handle.flush()
            fsync_directory(self.path.parent)
            self._trim()
        return event

    def records(self) -> tuple[CatalogLineageEvent, ...]:
        if not self.path.is_file():
            return ()
        output: list[CatalogLineageEvent] = []
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError:
            return ()
        for line in text.splitlines():
            try:
                raw = json.loads(line)
                if isinstance(raw, Mapping):
                    output.append(_event_from_dict(raw))
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
        return tuple(output)

    def trace(self, object_id: str, *, limit: int = 200) -> tuple[CatalogLineageEvent, ...]:
        target = str(object_id or "").strip()
        if not target:
            return ()
        selected = [
            event for event in self.records()
            if event.subject_id == target or target in event.related_ids
        ]
        return tuple(selected[-max(1, int(limit)):])

    def usage(
        self,
        object_id: str,
        *,
        limit: int = 200,
    ) -> tuple[CatalogLineageEvent, ...]:
        target = str(object_id or "").strip()
        return tuple(
            event for event in self.trace(target, limit=limit)
            if event.action in {
                CatalogLineageAction.RETRIEVED,
                CatalogLineageAction.USED,
                CatalogLineageAction.USED_BY,
            }
        )

    def used_by(
        self,
        object_id: str,
        *,
        limit: int = 200,
    ) -> tuple[CatalogLineageEvent, ...]:
        target = str(object_id or "").strip()
        return tuple(
            event for event in self.trace(target, limit=limit)
            if (
                event.subject_id == target
                and event.action is CatalogLineageAction.USED_BY
            )
        )

    def derived_from(
        self,
        object_id: str,
        *,
        limit: int = 200,
    ) -> tuple[CatalogLineageEvent, ...]:
        target = str(object_id or "").strip()
        return tuple(
            event for event in self.trace(target, limit=limit)
            if (
                event.subject_id == target
                and event.action is CatalogLineageAction.DERIVED_FROM
            )
        )

    def _trim(self) -> None:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        if len(lines) <= MAX_CATALOG_LINEAGE_RECORDS:
            return
        temp = self.path.with_name(
            f".{self.path.name}.tmp-{uuid.uuid4().hex[:8]}")
        try:
            temp.write_text(
                "\n".join(lines[-MAX_CATALOG_LINEAGE_RECORDS:]) + "\n",
                encoding="utf-8",
            )
            temp.replace(self.path)
        finally:
            try:
                temp.unlink()
            except OSError:
                pass


def _event_from_dict(raw: Mapping[str, object]) -> CatalogLineageEvent:
    related = raw.get("related_ids")
    metadata = raw.get("metadata")
    return CatalogLineageEvent(
        event_id=str(raw.get("event_id") or ""),
        action=str(raw.get("action") or "created"),
        subject_id=str(raw.get("subject_id") or ""),
        related_ids=tuple(
            str(item) for item in related
            if isinstance(item, str)
        ) if isinstance(related, list) else (),
        tenant_id=str(raw.get("tenant_id") or ""),
        project_id=str(raw.get("project_id") or ""),
        workspace_id=str(raw.get("workspace_id") or ""),
        agent_id=str(raw.get("agent_id") or ""),
        principal_id=str(raw.get("principal_id") or ""),
        task_id=str(raw.get("task_id") or ""),
        execution_id=str(raw.get("execution_id") or ""),
        source=str(raw.get("source") or ""),
        source_system=str(raw.get("source_system") or ""),
        source_version=str(raw.get("source_version") or ""),
        source_digest=str(raw.get("source_digest") or ""),
        at=float(str(raw.get("at") or 0.0)),
        metadata=(
            dict(metadata) if isinstance(metadata, Mapping) else {}
        ),
    )


__all__ = ["LocalCatalogLineageStore", "MAX_CATALOG_LINEAGE_RECORDS"]
