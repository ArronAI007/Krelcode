"""Append-only invalidation propagation reports."""

from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path
from typing import Mapping

from krelcode.contracts.catalog import CatalogInvalidationReport, CatalogInvalidationStatus
from krelcode.core.durable_files import fsync_directory

MAX_CATALOG_INVALIDATION_RECORDS = 50_000


class LocalCatalogInvalidationStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()

    def append(
        self,
        *,
        root_object_id: str,
        status: CatalogInvalidationStatus | str,
        source_system: str = "",
        affected_object_ids: tuple[str, ...] = (),
        invalidated_object_ids: tuple[str, ...] = (),
        failed_object_ids: tuple[str, ...] = (),
        missing_object_ids: tuple[str, ...] = (),
        skip_reasons: Mapping[str, str] | None = None,
        metadata: Mapping[str, object] | None = None,
        report_id: str = "",
        started_at: float = 0.0,
        completed_at: float = 0.0,
    ) -> CatalogInvalidationReport:
        report = CatalogInvalidationReport(
            report_id=report_id or f"catinv-{uuid.uuid4().hex[:16]}",
            root_object_id=root_object_id,
            status=status,
            started_at=started_at,
            completed_at=completed_at,
            affected_object_ids=affected_object_ids,
            invalidated_object_ids=invalidated_object_ids,
            failed_object_ids=failed_object_ids,
            missing_object_ids=missing_object_ids,
            skip_reasons=skip_reasons or {},
            source_system=source_system,
            metadata=metadata or {},
        )
        return self.append_report(report)

    def append_report(
        self,
        report: CatalogInvalidationReport,
    ) -> CatalogInvalidationReport:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(
                    report.to_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ) + "\n")
                handle.flush()
            fsync_directory(self.path.parent)
            self._trim()
        return report

    def records(self) -> tuple[CatalogInvalidationReport, ...]:
        if not self.path.is_file():
            return ()
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return ()
        output: list[CatalogInvalidationReport] = []
        for line in lines:
            try:
                raw = json.loads(line)
                if isinstance(raw, Mapping):
                    output.append(CatalogInvalidationReport.from_dict(raw))
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
        return tuple(output)

    def latest(self) -> tuple[CatalogInvalidationReport, ...]:
        by_id: dict[str, CatalogInvalidationReport] = {}
        for report in self.records():
            by_id[report.report_id] = report
        return tuple(by_id.values())

    def get(self, report_id: str) -> CatalogInvalidationReport | None:
        target = str(report_id or "")
        for report in reversed(self.records()):
            if report.report_id == target:
                return report
        return None

    def incomplete(self) -> tuple[CatalogInvalidationReport, ...]:
        return tuple(
            report for report in self.latest()
            if report.status is not CatalogInvalidationStatus.COMPLETED
        )

    def _trim(self) -> None:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        if len(lines) <= MAX_CATALOG_INVALIDATION_RECORDS:
            return
        temporary = self.path.with_name(
            f".{self.path.name}.tmp-{uuid.uuid4().hex[:8]}")
        try:
            temporary.write_text(
                "\n".join(lines[-MAX_CATALOG_INVALIDATION_RECORDS:]) + "\n",
                encoding="utf-8",
            )
            temporary.replace(self.path)
        finally:
            try:
                temporary.unlink()
            except OSError:
                pass


__all__ = [
    "LocalCatalogInvalidationStore",
    "MAX_CATALOG_INVALIDATION_RECORDS",
]
