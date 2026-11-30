"""Append-only DependencyDelta store and promotion advisor."""

from __future__ import annotations

import json
import os
import threading
from dataclasses import replace
from pathlib import Path
from typing import Mapping

from ..contracts.environment_dependency import (
    DependencyDelta,
    DependencyPromotionCandidate,
    DependencyPromotionStatus,
)


class LocalDependencyDeltaStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()

    def record(self, delta: DependencyDelta) -> DependencyDelta:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor = os.open(
                self.path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o600,
            )
            with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(
                    delta.to_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    default=str,
                ) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(self.path, 0o600)
            return delta

    def list(self) -> tuple[DependencyDelta, ...]:
        with self._lock:
            try:
                lines = self.path.read_text(
                    encoding="utf-8", errors="replace").splitlines()
            except OSError:
                return ()
        output: list[DependencyDelta] = []
        for line in lines:
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(raw, Mapping):
                continue
            try:
                output.append(DependencyDelta.from_mapping(raw))
            except (TypeError, ValueError):
                continue
        return tuple(output)

    def promotion_candidates(
        self,
        *,
        min_occurrences: int = 3,
        min_success_rate: float = 0.8,
    ) -> tuple[DependencyPromotionCandidate, ...]:
        deltas = self.list()
        groups: dict[str, list[DependencyDelta]] = {}
        for delta in deltas:
            groups.setdefault(delta.signature, []).append(delta)
        candidates: list[DependencyPromotionCandidate] = []
        for signature, values in groups.items():
            successful = sum(1 for item in values if item.success)
            success_rate = successful / len(values)
            if (
                len(values) < max(1, int(min_occurrences))
                or success_rate < max(0.0, float(min_success_rate))
            ):
                continue
            representative = values[-1]
            average_duration = sum(
                item.install_duration_ms for item in values) / len(values)
            candidates.append(DependencyPromotionCandidate(
                signature=signature,
                template_id=representative.base_template_id,
                template_version=representative.base_template_version,
                occurrences=len(values),
                success_rate=success_rate,
                install_duration_ms_average=average_duration,
                delta=replace(
                    representative,
                    promotion_status=DependencyPromotionStatus.CANDIDATE,
                ),
            ))
        return tuple(sorted(
            candidates,
            key=lambda item: (-item.occurrences, -item.success_rate),
        ))

    def mark_status(
        self,
        task_id: str,
        status: DependencyPromotionStatus | str,
    ) -> DependencyDelta | None:
        values = list(self.list())
        selected = next(
            (item for item in reversed(values) if item.task_id == task_id),
            None,
        )
        if selected is None:
            return None
        with self._lock:
            temporary = self.path.with_name(
                f".{self.path.name}.{os.getpid()}.tmp")
            with open(temporary, "w", encoding="utf-8") as handle:
                for item in values:
                    current = (
                        replace(item, promotion_status=status)
                        if item is selected
                        or (
                            item.task_id == task_id
                            and item.recorded_at == selected.recorded_at
                        )
                        else item
                    )
                    handle.write(json.dumps(
                        current.to_dict(),
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                        default=str,
                    ) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        return replace(selected, promotion_status=status)


__all__ = ["LocalDependencyDeltaStore"]
