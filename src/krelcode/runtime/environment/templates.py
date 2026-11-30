"""Capability-based Environment templates for shell, code and AIO tasks."""

from __future__ import annotations

from dataclasses import replace
from enum import Enum

from ...contracts.environment_models import (
    CleanupMode,
    CleanupPolicy,
    EnvironmentContract,
    EnvironmentImage,
    EnvironmentKind,
    EnvironmentWorkspacePolicy,
    PersistencePolicy,
)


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
            retain_workspace=base.persistence.retain_workspace,
        ),
        cleanup=CleanupPolicy(
            on_success=CleanupMode.ON_SUCCESS,
            on_failure=CleanupMode.ON_TERMINAL,
            revoke_secrets=True,
            require_artifact_transfer=True,
        ),
        workspace=EnvironmentWorkspacePolicy(enabled=True),
        metadata=metadata,
    )


__all__ = [
    "EnvironmentTemplateName",
    "build_task_environment_contract",
]
