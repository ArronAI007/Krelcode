"""Capability-based Environment templates for shell, code and AIO tasks."""

from __future__ import annotations

import time
from dataclasses import replace
from enum import Enum
from typing import Any, Callable, Mapping, Sequence

from krelcode.contracts.environment import stale_container_sessions
from krelcode.contracts.environment_models import CleanupMode, CleanupPolicy, EnvironmentContract, EnvironmentImage, EnvironmentKind, EnvironmentWorkspacePolicy, PersistencePolicy


class EnvironmentTemplateName(str, Enum):
    LOCAL = "local"
    SHELL = "shell"
    CODE = "code"
    AIO = "aio"


def build_task_environment_contract(
    base: EnvironmentContract,
    template: EnvironmentTemplateName | str,
) -> EnvironmentContract:
    selected = (
        template
        if isinstance(template, EnvironmentTemplateName)
        else EnvironmentTemplateName(str(template))
    )
    if selected is EnvironmentTemplateName.LOCAL:
        return base
    if selected is EnvironmentTemplateName.SHELL:
        return replace(
            base,
            environment_id=f"{base.environment_id}:shell",
            metadata={
                **dict(base.metadata),
                "template": "shell",
                "required_features": ["code_execution"],
                "available_dependencies": [],
            },
        )
    kind = (
        EnvironmentKind.CONTAINER
        if EnvironmentKind(base.kind) is EnvironmentKind.CONTAINER
        else EnvironmentKind.ISOLATED_WORKSPACE
    )
    required_features = ["code_execution"]
    if selected is EnvironmentTemplateName.AIO:
        required_features.append("browser")
    raw_dependencies = base.metadata.get("available_dependencies")
    dependencies = (
        [str(item) for item in raw_dependencies]
        if isinstance(raw_dependencies, (list, tuple, set, frozenset))
        else []
    )
    metadata = {
        **dict(base.metadata),
        "template": selected.value,
        "required_features": required_features,
        "available_dependencies": dependencies,
    }
    return replace(
        base,
        environment_id=f"{base.environment_id}:{selected.value}",
        kind=kind,
        image=base.image if kind is EnvironmentKind.CONTAINER else (
            EnvironmentImage()),
        mounts=base.mounts if kind is EnvironmentKind.CONTAINER else (),
        persistence=PersistencePolicy(
            mode=base.persistence.mode,
            snapshot_on_start=True,
            snapshot_on_complete=True,
            snapshot_on_failure=True,
            retain_workspace=base.persistence.retain_workspace,
        ),
        cleanup=CleanupPolicy(
            on_success=CleanupMode.KEEP,
            on_failure=CleanupMode.KEEP,
            revoke_secrets=True,
            require_artifact_transfer=True,
        ),
        workspace=EnvironmentWorkspacePolicy(enabled=True),
        metadata=metadata,
    )


class ContainerGCManager:
    """Unified GC for image cache entries and retired container sessions."""

    def __init__(
        self,
        image_cache: Any,
        session_manager: Any = None,
        *,
        event_sink: Callable[[Mapping[str, object]], None] | None = None,
    ) -> None:
        self.image_cache = image_cache
        self.session_manager = session_manager
        self.event_sink = event_sink

    def run(
        self,
        refs: Sequence[Any] = (),
        *,
        keep_images: Sequence[str] = (),
        max_age_seconds: float = 0,
        max_images: int = 0,
        remove_from_engine: bool = False,
        active_session_ids: Sequence[str] = (),
        default_retention_days: int = 7,
        remove_volumes: bool = False,
        dry_run: bool = False,
    ) -> dict[str, object]:
        keep = [str(item) for item in keep_images]
        if max_images > 0 and self.image_cache is not None:
            stats = self.image_cache.stats()
            raw_entries = stats.get("entries") if isinstance(stats, Mapping) else []
            entries = raw_entries if isinstance(raw_entries, list) else []
            ordered = sorted(
                (item for item in entries if isinstance(item, Mapping)),
                key=lambda item: float(str(item.get("last_used_at") or item.get("pulled_at") or 0.0)),
                reverse=True)
            for item in ordered[:max_images]:
                spec = str(item.get("image_spec") or item.get("image_reference") or "")
                if spec and spec not in keep:
                    keep.append(spec)
        image_report: dict[str, object] = {}
        if self.image_cache is not None:
            image_report = self.image_cache.prune(
                keep=keep, max_age_seconds=float(max_age_seconds),
                remove_from_engine=bool(remove_from_engine), dry_run=bool(dry_run))
        swept: list[str] = []
        if self.session_manager is not None and refs:
            if dry_run:
                stale = stale_container_sessions(
                    refs, active_session_ids=active_session_ids,
                    now=time.time(), default_retention_days=default_retention_days)
                swept = [str(getattr(item, "session_id", item)) for item in stale]
            else:
                swept = list(self.session_manager.sweep_orphans(
                    refs, active_session_ids=active_session_ids,
                    default_retention_days=default_retention_days,
                    remove_volumes=bool(remove_volumes)))
        report: dict[str, object] = {
            "schema": "container-gc-v1",
            "images": image_report,
            "swept_sessions": swept,
            "dry_run": bool(dry_run),
            "max_images": int(max_images),
            "timestamp": time.time(),
        }
        removed_images = image_report.get("removed") if isinstance(image_report, Mapping) else []
        removed_count = len(removed_images) if isinstance(removed_images, list) else 0
        if self.event_sink is not None:
            try:
                self.event_sink({
                    "event_type": "container.gc_completed",
                    "timestamp": report["timestamp"],
                    "removed_images": removed_count,
                    "swept_sessions": len(swept), "dry_run": bool(dry_run)})
            except Exception:
                pass
        return report


__all__ = [
    "ContainerGCManager",
    "EnvironmentTemplateName",
    "build_task_environment_contract",
]