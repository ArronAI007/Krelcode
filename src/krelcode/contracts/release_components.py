"""Release component identities and dependency compatibility."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Sequence

from .runtime_release import RuntimeReleaseManifest


@dataclass(frozen=True)
class ReleaseComponentRequirement:
    component: str
    versions: tuple[str, ...] = ()
    digests: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "component", str(self.component or "").strip())
        if not self.component:
            raise ValueError("ReleaseComponentRequirement.component 不能为空")
        for name in ("versions", "digests"):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip()
                    for item in getattr(self, name)
                    if str(item).strip()
                )),
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "component": self.component,
            "versions": list(self.versions),
            "digests": list(self.digests),
        }


@dataclass(frozen=True)
class ReleaseComponent:
    name: str
    version: str = ""
    digest: str = ""
    requirements: tuple[ReleaseComponentRequirement, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "name", str(self.name or "").strip())
        object.__setattr__(
            self, "version", str(self.version or "").strip())
        object.__setattr__(
            self, "digest", str(self.digest or "").strip())
        if not self.name:
            raise ValueError("ReleaseComponent.name 不能为空")
        object.__setattr__(
            self,
            "requirements",
            tuple(self.requirements),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "version": self.version,
            "digest": self.digest,
            "requirements": [
                item.to_dict() for item in self.requirements
            ],
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "ReleaseComponent":
        requirements = raw.get("requirements")
        metadata = raw.get("metadata")
        return cls(
            name=str(raw.get("name") or ""),
            version=str(raw.get("version") or ""),
            digest=str(raw.get("digest") or ""),
            requirements=tuple(
                ReleaseComponentRequirement(
                    component=str(item.get("component") or ""),
                    versions=_strings(item.get("versions")),
                    digests=_strings(item.get("digests")),
                )
                for item in requirements
                if isinstance(item, Mapping)
            ) if isinstance(requirements, list) else (),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )


@dataclass(frozen=True)
class ReleaseCompatibilityReport:
    passed: bool
    issues: tuple[str, ...] = ()
    build_order: tuple[str, ...] = ()
    rollback_order: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "passed": self.passed,
            "issues": list(self.issues),
            "build_order": list(self.build_order),
            "rollback_order": list(self.rollback_order),
        }


def evaluate_release_compatibility(
    components: Sequence[ReleaseComponent],
) -> ReleaseCompatibilityReport:
    ordered = tuple(components)
    by_name: dict[str, ReleaseComponent] = {}
    issues: list[str] = []
    for component in ordered:
        if component.name in by_name:
            issues.append(f"duplicate-component:{component.name}")
        else:
            by_name[component.name] = component
    if issues:
        return ReleaseCompatibilityReport(False, tuple(issues))
    dependencies: dict[str, set[str]] = {
        name: set() for name in by_name
    }
    for component in ordered:
        for requirement in component.requirements:
            dependency = by_name.get(requirement.component)
            if dependency is None:
                issues.append(
                    f"missing-dependency:{component.name}->"
                    f"{requirement.component}")
                continue
            if (
                requirement.versions
                and dependency.version not in requirement.versions
            ):
                issues.append(
                    f"version-mismatch:{component.name}->"
                    f"{dependency.name}:{dependency.version}")
            if (
                requirement.digests
                and dependency.digest not in requirement.digests
            ):
                issues.append(
                    f"digest-mismatch:{component.name}->"
                    f"{dependency.name}:{dependency.digest}")
            dependencies[component.name].add(dependency.name)
    if issues:
        return ReleaseCompatibilityReport(False, tuple(issues))
    pending = {name: set(values) for name, values in dependencies.items()}
    build_order: list[str] = []
    while pending:
        ready = sorted(
            name for name, values in pending.items() if not values)
        if not ready:
            return ReleaseCompatibilityReport(
                False,
                ("dependency-cycle:" + ",".join(sorted(pending)),),
            )
        for name in ready:
            build_order.append(name)
            pending.pop(name)
        for values in pending.values():
            values.difference_update(ready)
    return ReleaseCompatibilityReport(
        True,
        build_order=tuple(build_order),
        rollback_order=tuple(reversed(build_order)),
    )


def release_components_from_manifest(
    manifest: RuntimeReleaseManifest,
    *,
    dependencies: Mapping[
        str, Sequence[ReleaseComponentRequirement]
    ] | None = None,
) -> tuple[ReleaseComponent, ...]:
    output: list[ReleaseComponent] = []
    for name, digest in manifest.component_hashes().items():
        record = getattr(manifest, name)
        version = str(
            record.get("version")
            or record.get("release_id")
            or record.get("release_hash")
            or record.get("profile_hash")
            or record.get("hash")
            or ""
        )
        output.append(ReleaseComponent(
            name=name,
            version=version,
            digest=digest,
            requirements=tuple(
                (dependencies or {}).get(name, ())),
            metadata={
                "source": "RuntimeReleaseManifest",
                "component_keys": sorted(record),
            },
        ))
    return tuple(output)


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value else ()
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(
        str(item).strip() for item in value if str(item).strip()))


__all__ = [
    "ReleaseComponent",
    "ReleaseComponentRequirement",
    "ReleaseCompatibilityReport",
    "evaluate_release_compatibility",
    "release_components_from_manifest",
]
