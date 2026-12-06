"""Content-addressed manifests for complete Skill packages."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Mapping


_IGNORED_DIRECTORIES = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".pytest_cache",
    "__pycache__",
    ".krelcode-run",
})
_IGNORED_FILES = frozenset({".DS_Store"})


@dataclass(frozen=True)
class SkillPackageFile:
    path: str
    digest: str
    size: int
    mode: int = 0o600

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", str(self.path or "").strip())
        object.__setattr__(
            self, "digest", str(self.digest or "").strip())
        object.__setattr__(self, "size", max(0, int(self.size)))
        object.__setattr__(self, "mode", int(self.mode) & 0o777)
        if not self.path or not self.digest:
            raise ValueError("SkillPackageFile 缺少 path/digest")

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "digest": self.digest,
            "size": self.size,
            "mode": self.mode,
        }


@dataclass(frozen=True)
class SkillPackageManifest:
    digest: str
    files: tuple[SkillPackageFile, ...] = ()
    excluded_paths: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "digest", str(self.digest or "").strip())
        object.__setattr__(
            self,
            "files",
            tuple(sorted(self.files, key=lambda item: item.path)),
        )
        object.__setattr__(
            self,
            "excluded_paths",
            tuple(sorted(dict.fromkeys(self.excluded_paths))),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        if not self.digest:
            raise ValueError("SkillPackageManifest 缺少 digest")

    @property
    def total_bytes(self) -> int:
        return sum(item.size for item in self.files)

    def to_dict(self) -> dict[str, object]:
        return {
            "digest": self.digest,
            "files": [item.to_dict() for item in self.files],
            "file_count": len(self.files),
            "total_bytes": self.total_bytes,
            "excluded_paths": list(self.excluded_paths),
            "metadata": dict(self.metadata),
        }


class PackageDirectoryIndex:
    """Cache directory listings while still stat-ing every file.

    Directory mtime detects file additions/removals; file stat detects content
    changes.  This avoids repeating os.scandir/sort on stable skill trees
    without weakening drift detection.
    """

    def __init__(self) -> None:
        self._cache: dict[Path, tuple[int, tuple[str, ...]]] = {}
        self._lock = threading.RLock()

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()

    def names(self, path: Path) -> tuple[str, ...]:
        try:
            mtime = path.stat().st_mtime_ns
        except OSError:
            return ()
        with self._lock:
            cached = self._cache.get(path)
            if cached is not None and cached[0] == mtime:
                return cached[1]
        try:
            names = tuple(sorted(os.listdir(path)))
        except OSError:
            return ()
        with self._lock:
            self._cache[path] = (mtime, names)
        return names


def package_stat_signature(
    directory: Path,
    skill_file: Path,
    *,
    index: PackageDirectoryIndex | None = None,
) -> tuple[tuple[object, ...], ...]:
    """Cheap change signature for a package without reading file contents."""
    root = Path(directory).resolve()
    marker = Path(skill_file).resolve()
    if marker != root and root not in marker.parents:
        raise ValueError("SKILL.md 必须位于 Skill 包目录内")
    if not root.is_dir() or not marker.is_file():
        raise OSError("Skill 包目录或 SKILL.md 不存在")
    entries: list[tuple[object, ...]] = []

    def walk(current_path: Path) -> None:
        names = (
            index.names(current_path)
            if index is not None else tuple(sorted(os.listdir(current_path)))
        )
        for name in names:
            if name in _IGNORED_DIRECTORIES:
                continue
            path = current_path / name
            relative = path.relative_to(root).as_posix()
            if path.is_dir() and not path.is_symlink():
                walk(path)
                continue
            if path.is_symlink() and path.is_dir():
                entries.append(("excluded", relative))
                continue
            if name in _IGNORED_FILES:
                continue
            if path.is_symlink():
                resolved = path.resolve()
                if resolved != root and root not in resolved.parents:
                    entries.append(("excluded", relative))
                    continue
            if not path.is_file():
                entries.append(("excluded", relative))
                continue
            try:
                info = path.stat()
            except OSError:
                entries.append(("excluded", relative))
                continue
            entries.append((
                relative,
                info.st_size,
                info.st_mtime_ns,
                stat.S_IMODE(info.st_mode),
            ))

    walk(root)
    return tuple(entries)


def build_skill_package_manifest(
    directory: Path,
    skill_file: Path,
) -> SkillPackageManifest:
    """Hash every readable regular file that belongs to one Skill package."""

    root = Path(directory).resolve()
    marker = Path(skill_file).resolve()
    if marker != root and root not in marker.parents:
        raise ValueError("SKILL.md 必须位于 Skill 包目录内")
    if not root.is_dir() or not marker.is_file():
        raise OSError("Skill 包目录或 SKILL.md 不存在")
    files: list[SkillPackageFile] = []
    excluded: list[str] = []
    for current, directories, filenames in os.walk(
        root,
        followlinks=False,
    ):
        current_path = Path(current)
        retained_directories = []
        for name in sorted(directories):
            if name in _IGNORED_DIRECTORIES:
                continue
            child = current_path / name
            if child.is_symlink():
                excluded.append(child.relative_to(root).as_posix())
                continue
            retained_directories.append(name)
        directories[:] = retained_directories
        for filename in sorted(filenames):
            if filename in _IGNORED_FILES:
                continue
            path = current_path / filename
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                resolved = path.resolve()
                if resolved != root and root not in resolved.parents:
                    excluded.append(relative)
                    continue
            if not path.is_file():
                excluded.append(relative)
                continue
            try:
                content = path.read_bytes()
            except OSError:
                excluded.append(relative)
                continue
            files.append(SkillPackageFile(
                path=relative,
                digest=hashlib.sha256(content).hexdigest(),
                size=len(content),
                mode=stat.S_IMODE(path.stat().st_mode),
            ))
    relative_marker = marker.relative_to(root).as_posix()
    if not any(item.path == relative_marker for item in files):
        raise OSError("Skill 包清单未包含 SKILL.md")
    payload = {
        "schema_version": 1,
        "files": [item.to_dict() for item in files],
    }
    digest = hashlib.sha256(
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return SkillPackageManifest(
        digest=digest,
        files=tuple(files),
        excluded_paths=tuple(excluded),
        metadata={"schema_version": 1},
    )


def package_signature_fingerprint(
    signature: tuple[tuple[object, ...], ...],
) -> str:
    """Compact digest of a stat signature for asset metadata."""
    payload = json.dumps(signature, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


__all__ = [
    "SkillPackageFile",
    "SkillPackageManifest",
    "build_skill_package_manifest",
    "PackageDirectoryIndex",
    "package_signature_fingerprint",
    "package_stat_signature",
]
