"""Skill 领域模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from krelcode.contracts.asset import AssetEnvelope, AssetScope
from .package import (
    package_signature_fingerprint,
    package_stat_signature,
)


class SkillError(Exception):
    """Skill 不存在、不可调用或资源非法。"""


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    directory: Path
    skill_file: Path
    source: str
    user_invocable: bool = True
    disable_model_invocation: bool = False
    argument_hint: str = ""
    allowed_tools: Tuple[str, ...] = ()
    version: str = ""
    license: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    owner: str = ""
    applicability: str = ""
    required_tools: Tuple[str, ...] = ()
    required_permissions: Tuple[str, ...] = ()
    required_environment: Tuple[str, ...] = ()
    input_contract: str = ""
    output_contract: str = ""
    acceptance_contract: Tuple[str, ...] = ()
    dependencies: Tuple[str, ...] = ()
    tests: Tuple[str, ...] = ()
    supported_models: Tuple[str, ...] = ()
    deprecated: bool = False
    asset: Optional[AssetEnvelope] = None

    def __post_init__(self) -> None:
        if self.asset is None:
            raw_derived = self.metadata.get("derived_from")
            derived_from = (
                tuple(str(item) for item in raw_derived)
                if isinstance(raw_derived, (list, tuple)) else ()
            )
            raw_scope = str(self.metadata.get("scope") or "").lower()
            try:
                scope = AssetScope(raw_scope)
            except ValueError:
                scope = (
                    AssetScope.PROJECT
                    if self.source.startswith("project:")
                    else AssetScope.GLOBAL
                    if self.source.startswith(("global:", "builtin:"))
                    else AssetScope.USER
                )
            try:
                stat = self.skill_file.stat()
                created_at = stat.st_mtime
                updated_at = stat.st_mtime
                package_signature = package_stat_signature(
                    self.directory, self.skill_file)
            except (OSError, ValueError):
                created_at = updated_at = 0.0
                package_signature = ()
            # Package hashing is deliberately deferred until selection/load/
            # release.  Discovery only records a cheap stat signature, so
            # drift can still be detected without reading every asset.
            content_digest = ""
            package_metadata: dict[str, object] = {
                "package_signature": package_signature_fingerprint(
                    package_signature),
            }
            object.__setattr__(self, "asset", AssetEnvelope(
                asset_id=f"skill:{self.name}",
                asset_type="skill",
                scope=scope,
                owner=self.owner,
                tenant_id=str(self.metadata.get("tenant_id") or ""),
                organization_id=str(
                    self.metadata.get("organization_id") or ""),
                project_id=str(self.metadata.get("project_id") or ""),
                version=self.version,
                created_at=created_at,
                updated_at=updated_at,
                content_digest=content_digest,
                policy_version=str(
                    self.metadata.get("policy_version") or ""),
                retention=str(
                    self.metadata.get("retention") or "project"),
                derived_from=derived_from,
                metadata={
                    "skill_source": self.source,
                    **package_metadata,
                },
            ))

    @property
    def release_ready(self) -> bool:
        return bool(
            self.version
            and self.owner
            and self.description
            and self.applicability
            and self.required_tools
            and self.acceptance_contract
            and self.tests
        )

    @property
    def location(self) -> str:
        return str(self.skill_file)


@dataclass(frozen=True)
class SkillResource:
    path: str
    kind: str
    size: int


@dataclass(frozen=True)
class SkillIssue:
    path: Path
    message: str


@dataclass(frozen=True)
class SkillReloadReport:
    skills: Tuple[Skill, ...]
    issues: Tuple[SkillIssue, ...]

    @property
    def count(self) -> int:
        return len(self.skills)
