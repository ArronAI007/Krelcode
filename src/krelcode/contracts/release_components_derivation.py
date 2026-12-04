"""Derivations over ``release_components`` contracts."""

from __future__ import annotations

from .runtime_release import RuntimeReleaseManifest
from typing import Mapping, Sequence
from .release_components import ReleaseCompatibilityReport, ReleaseComponent, ReleaseComponentRequirement

__all__ = [
    "evaluate_release_compatibility",
    "release_components_from_manifest",
]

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
