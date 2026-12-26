"""Cached Skill package manifests and integrity verification.

Discovery records a cheap stat signature; hashing is deferred until a Skill is
selected, loaded, read, run or released.  Keeping this state separate from the
catalogue manager keeps file-size and responsibility boundaries clear.
"""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path
from dataclasses import replace

from .models import Skill, SkillError
from .package import (
    PackageDirectoryIndex,
    SkillPackageManifest,
    build_skill_package_manifest,
    package_signature_fingerprint,
    package_stat_signature,
)
from .selection import SkillSelectionDecision

PackageSignature = tuple[tuple[object, ...], ...]


def assert_package_file_matches(
    manifest: SkillPackageManifest,
    root: Path,
    path: Path,
    data: bytes,
) -> None:
    relative = path.relative_to(root).as_posix()
    expected = next(
        (item.digest for item in manifest.files if item.path == relative),
        "",
    )
    if not expected:
        raise SkillError(f"Skill 文件不在 package manifest 中: {relative}")
    if hashlib.sha256(data).hexdigest() != expected:
        raise SkillError(
            f"Skill 文件在加载期间发生变化: {relative}；请重试")


class SkillPackageCache:
    def __init__(self) -> None:
        self._cache: dict[
            tuple[str, str],
            tuple[PackageSignature, SkillPackageManifest],
        ] = {}
        self._lock = threading.RLock()
        self._index = PackageDirectoryIndex()

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
            self._index.clear()

    def manifest(
        self,
        skill: Skill,
        *,
        signature: PackageSignature | None = None,
    ) -> SkillPackageManifest:
        key = (str(skill.directory), str(skill.skill_file))
        current = (
            package_stat_signature(
                skill.directory, skill.skill_file, index=self._index)
            if signature is None else signature
        )
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and cached[0] == current:
                manifest = cached[1]
            else:
                manifest = build_skill_package_manifest(
                    skill.directory,
                    skill.skill_file,
                )
                self._cache[key] = (current, manifest)
            self._attach(skill, manifest, current)
        return manifest

    def verify(
        self,
        skill: Skill,
        *,
        selection: SkillSelectionDecision | None = None,
    ) -> SkillPackageManifest:
        if skill.asset is None:
            raise SkillError(f"skill {skill.name!r} 缺少完整包摘要")
        selection_digest = (
            selection.metadata.get("package_digest")
            if selection is not None else None
        )
        if (
            isinstance(selection_digest, str)
            and selection_digest
            and skill.asset.content_digest == selection_digest
        ):
            key = (str(skill.directory), str(skill.skill_file))
            with self._lock:
                cached = self._cache.get(key)
            if cached is not None and cached[1].digest == selection_digest:
                return cached[1]
            # A cache miss keeps the digest check rather than trusting stale
            # discovery state; this path should be rare.
            return self.manifest(skill)
        try:
            signature = package_stat_signature(
                skill.directory, skill.skill_file, index=self._index)
        except (OSError, ValueError) as exc:
            raise SkillError(f"读取 Skill package 失败: {exc}") from exc
        baseline = skill.asset.metadata.get("package_signature")
        if (
            baseline is not None
            and baseline != package_signature_fingerprint(signature)
        ):
            raise SkillError(
                f"skill {skill.name!r} 的 package 内容已变化，"
                "请先 /skills reload")
        try:
            current = self.manifest(skill, signature=signature)
        except (OSError, ValueError) as exc:
            raise SkillError(f"读取 Skill package 失败: {exc}") from exc
        if skill.asset is None or current.digest != skill.asset.content_digest:
            raise SkillError(
                f"skill {skill.name!r} 的 package 内容已变化，"
                "请先 /skills reload")
        return current

    @staticmethod
    def _attach(
        skill: Skill,
        manifest: SkillPackageManifest,
        signature: PackageSignature,
    ) -> None:
        asset = skill.asset
        if asset is None:
            return
        if (
            asset.content_digest == manifest.digest
            and asset.metadata.get("package_file_count")
            == len(manifest.files)
        ):
            return
        metadata = {
            **asset.metadata,
            "package_files": [item.to_dict() for item in manifest.files],
            "package_file_count": len(manifest.files),
            "package_total_bytes": manifest.total_bytes,
            "excluded_paths": list(manifest.excluded_paths),
            "package_signature": package_signature_fingerprint(signature),
        }
        object.__setattr__(
            skill,
            "asset",
            replace(asset, content_digest=manifest.digest, metadata=metadata),
        )


__all__ = [
    "PackageSignature",
    "SkillPackageCache",
    "assert_package_file_matches",
]
