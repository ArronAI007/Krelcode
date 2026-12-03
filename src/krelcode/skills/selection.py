"""Progressive Skill disclosure and runtime eligibility decisions."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Mapping, Sequence

from .models import Skill


class SkillStage(str, Enum):
    DISCOVERY = "discovery"
    SELECTION = "selection"
    EXECUTION = "execution"


class SkillAvailability(str, Enum):
    AVAILABLE = "available"
    DISCOVERABLE_ONLY = "discoverable_only"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class SkillSelectionRequest:
    task_goal: str = ""
    stage: SkillStage | str = SkillStage.SELECTION
    permission_mode: str = ""
    available_tools: tuple[str, ...] | None = None
    available_permissions: tuple[str, ...] | None = None
    available_environment: tuple[str, ...] | None = None
    available_dependencies: tuple[str, ...] | None = None
    model: str = ""
    principal_id: str = ""
    tenant_id: str = ""
    organization_id: str = ""
    project_id: str = ""
    session_id: str = ""
    task_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "stage", SkillStage(self.stage))
        for name in (
            "task_goal", "permission_mode", "model", "principal_id", "tenant_id",
            "organization_id", "project_id", "session_id", "task_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        for name in (
            "available_tools", "available_permissions",
            "available_environment", "available_dependencies",
        ):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(
                    self,
                    name,
                    tuple(dict.fromkeys(
                        text for item in value
                        if (text := str(item).strip())
                    )),
                )


@dataclass(frozen=True)
class SkillSelectionDecision:
    skill_name: str
    version: str
    source: str
    stage: SkillStage
    availability: SkillAvailability
    reason: str
    blockers: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    missing_tools: tuple[str, ...] = ()
    missing_permissions: tuple[str, ...] = ()
    missing_environment: tuple[str, ...] = ()
    missing_dependencies: tuple[str, ...] = ()
    model_compatible: bool = True
    identity_allowed: bool = True
    deprecated: bool = False
    manifest_hash: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "skill_name", "version", "source", "reason", "manifest_hash",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "stage", SkillStage(self.stage))
        object.__setattr__(
            self, "availability", SkillAvailability(self.availability))
        for name in (
            "blockers", "warnings", "missing_tools", "missing_permissions",
            "missing_environment", "missing_dependencies",
        ):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item) for item in getattr(self, name)
                    if str(item).strip()
                )),
            )
        object.__setattr__(self, "metadata", dict(self.metadata))

    @property
    def executable(self) -> bool:
        return self.availability is SkillAvailability.AVAILABLE

    def as_dict(self) -> dict[str, object]:
        return {
            "skill_name": self.skill_name,
            "version": self.version,
            "source": self.source,
            "stage": self.stage.value,
            "availability": self.availability.value,
            "reason": self.reason,
            "blockers": list(self.blockers),
            "warnings": list(self.warnings),
            "missing_tools": list(self.missing_tools),
            "missing_permissions": list(self.missing_permissions),
            "missing_environment": list(self.missing_environment),
            "missing_dependencies": list(self.missing_dependencies),
            "model_compatible": self.model_compatible,
            "identity_allowed": self.identity_allowed,
            "deprecated": self.deprecated,
            "manifest_hash": self.manifest_hash,
            "metadata": dict(self.metadata),
        }


def evaluate_skill_selection(
    skill: Skill,
    request: SkillSelectionRequest,
) -> SkillSelectionDecision:
    stage = SkillStage(request.stage)
    blockers: list[str] = []
    warnings: list[str] = []
    missing_tools = _missing(skill.required_tools, request.available_tools)
    missing_environment = _missing(
        skill.required_environment, request.available_environment)
    missing_dependencies = _missing(
        skill.dependencies, request.available_dependencies)
    missing_permissions = _missing_permissions(skill, request)
    model_compatible = _model_compatible(skill, request.model)
    identity_allowed = _identity_allowed(skill, request)

    if missing_tools:
        blockers.append("missing required tools: " + ", ".join(missing_tools))
    if missing_permissions:
        blockers.append(
            "missing required permissions: " + ", ".join(missing_permissions))
    if missing_environment:
        blockers.append(
            "missing required environment: "
            + ", ".join(missing_environment))
    if missing_dependencies:
        blockers.append(
            "missing dependencies: " + ", ".join(missing_dependencies))
    if not model_compatible:
        blockers.append(f"model incompatible: {request.model}")
    if not identity_allowed:
        blockers.append("tenant/project identity mismatch")
    if skill.deprecated:
        blockers.append("skill is deprecated")
    if not skill.version:
        warnings.append("skill has no version")
    if not skill.owner:
        warnings.append("skill has no owner")
    if not skill.release_ready:
        warnings.append("skill manifest is not release-ready")
    if not skill.required_permissions:
        warnings.append("skill declares no permission requirements")

    if stage is SkillStage.DISCOVERY and blockers:
        availability = SkillAvailability.DISCOVERABLE_ONLY
        reason = "discoverable but blocked for executable stages"
    elif blockers:
        availability = SkillAvailability.BLOCKED
        reason = blockers[0]
    else:
        availability = SkillAvailability.AVAILABLE
        reason = {
            SkillStage.DISCOVERY: "eligible for discovery",
            SkillStage.SELECTION: "selected candidate is eligible",
            SkillStage.EXECUTION: "execution prerequisites satisfied",
        }[stage]
    return SkillSelectionDecision(
        skill_name=skill.name,
        version=skill.version,
        source=skill.source,
        stage=stage,
        availability=availability,
        reason=reason,
        blockers=tuple(blockers),
        warnings=tuple(warnings),
        missing_tools=missing_tools,
        missing_permissions=missing_permissions,
        missing_environment=missing_environment,
        missing_dependencies=missing_dependencies,
        model_compatible=model_compatible,
        identity_allowed=identity_allowed,
        deprecated=skill.deprecated,
        manifest_hash=skill_manifest_hash(skill),
        metadata={
            "description": skill.description,
            "applicability": skill.applicability,
            "allowed_tools": list(skill.allowed_tools),
            "supported_models": list(skill.supported_models),
            "release_ready": skill.release_ready,
        },
    )


def skill_manifest_hash(skill: Skill) -> str:
    package_digest = (
        str(skill.asset.content_digest or "")
        if skill.asset is not None else ""
    )
    payload = json.dumps({
        "name": skill.name,
        "package_digest": package_digest,
        "description": skill.description,
        "version": skill.version,
        "owner": skill.owner,
        "applicability": skill.applicability,
        "required_tools": list(skill.required_tools),
        "required_permissions": list(skill.required_permissions),
        "required_environment": list(skill.required_environment),
        "input_contract": skill.input_contract,
        "output_contract": skill.output_contract,
        "acceptance_contract": list(skill.acceptance_contract),
        "dependencies": list(skill.dependencies),
        "tests": list(skill.tests),
        "supported_models": list(skill.supported_models),
        "deprecated": skill.deprecated,
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _missing(
    required: Sequence[str],
    available: Sequence[str] | None,
) -> tuple[str, ...]:
    if available is None:
        return ()
    available_set = set(available)
    return tuple(
        item for item in required
        if item not in available_set
    )


def _missing_permissions(
    skill: Skill,
    request: SkillSelectionRequest,
) -> tuple[str, ...]:
    if request.available_permissions is not None:
        return _missing(
            skill.required_permissions, request.available_permissions)
    mode = request.permission_mode.lower()
    if mode not in {"read-only", "plan"}:
        return ()
    denied_markers = (
        "write", "edit", "delete", "deploy", "execute", "command:write",
    )
    return tuple(
        permission for permission in skill.required_permissions
        if any(marker in permission.lower() for marker in denied_markers)
    )


def _model_compatible(skill: Skill, model: str) -> bool:
    if not model or not skill.supported_models:
        return True
    normalized = model.lower()
    return any(
        pattern == "*"
        or normalized == pattern.lower()
        or normalized.startswith(pattern.lower().removesuffix("*"))
        for pattern in skill.supported_models
    )


def _identity_allowed(
    skill: Skill,
    request: SkillSelectionRequest,
) -> bool:
    asset = skill.asset
    if asset is None:
        return True
    allowed, _reason = asset.allows_identity(
        principal_id=request.principal_id,
        tenant_id=request.tenant_id,
        organization_id=request.organization_id,
        project_id=request.project_id,
        session_id=request.session_id,
        task_id=request.task_id,
        require_scope_context=any((
            request.principal_id, request.tenant_id,
            request.organization_id, request.project_id,
            request.session_id, request.task_id,
        )),
    )
    return allowed


__all__ = [
    "SkillAvailability",
    "SkillSelectionDecision",
    "SkillSelectionRequest",
    "SkillStage",
    "evaluate_skill_selection",
    "skill_manifest_hash",
]
