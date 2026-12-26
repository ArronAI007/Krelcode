"""Versioned Skill release manifests and bounded rollback."""

from __future__ import annotations

from krelcode.core.layout import WorkspaceLayout
import json
import os
import shutil
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import List, Mapping, Optional

from krelcode.core.secret_guard import classify_secret_path
from krelcode.core.redact import SecretRedactor
from .models import Skill, SkillError
from .package import (
    SkillPackageManifest,
    build_skill_package_manifest,
)

SKILL_RELEASE_VERSION = 1


class SkillReleaseStatus(str, Enum):
    DRAFT = "draft"
    TESTED = "tested"
    REVIEWED = "reviewed"
    PUBLISHED = "published"
    DEPRECATED = "deprecated"
    ROLLED_BACK = "rolled_back"


@dataclass(frozen=True)
class SkillReleaseManifest:
    release_id: str
    name: str
    version: str
    source: str
    scope: str
    digest: str
    created_at: float
    skill_markdown: str
    package_snapshot_id: str = ""
    package_files: tuple[Mapping[str, object], ...] = ()
    previous_release_id: str = ""
    status: SkillReleaseStatus | str = SkillReleaseStatus.PUBLISHED
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", _release_status(self.status))
        object.__setattr__(
            self,
            "package_files",
            tuple(
                MappingProxyType(dict(item))
                for item in self.package_files
            ),
        )
        object.__setattr__(
            self,
            "metadata",
            MappingProxyType(dict(self.metadata)),
        )

    def as_dict(self, *, include_body: bool = True) -> dict[str, object]:
        record: dict[str, object] = {
            "type": "skill_release",
            "schema_version": SKILL_RELEASE_VERSION,
            "release_id": self.release_id,
            "name": self.name,
            "version": self.version,
            "source": self.source,
            "scope": self.scope,
            "digest": self.digest,
            "created_at": self.created_at,
            "package_snapshot_id": self.package_snapshot_id,
            "package_files": [
                dict(item) for item in self.package_files],
            "previous_release_id": self.previous_release_id,
            "status": SkillReleaseStatus(self.status).value,
            "metadata": dict(self.metadata),
        }
        if include_body:
            record["skill_markdown"] = self.skill_markdown
        return record

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "SkillReleaseManifest":
        if raw.get("type") != "skill_release":
            raise ValueError("不是 Skill release 记录")
        if int(str(raw.get("schema_version") or 0)) != SKILL_RELEASE_VERSION:
            raise ValueError("Skill release schema 不兼容")
        metadata_raw = raw.get("metadata")
        package_files_raw = raw.get("package_files")
        return cls(
            release_id=str(raw.get("release_id") or ""),
            name=str(raw.get("name") or ""),
            version=str(raw.get("version") or ""),
            source=str(raw.get("source") or ""),
            scope=str(raw.get("scope") or "custom"),
            digest=str(raw.get("digest") or ""),
            created_at=float(str(raw.get("created_at") or 0.0)),
            skill_markdown=str(raw.get("skill_markdown") or ""),
            package_snapshot_id=str(
                raw.get("package_snapshot_id") or ""),
            package_files=tuple(
                dict(item)
                for item in (
                    package_files_raw
                    if isinstance(package_files_raw, list) else ()
                )
                if isinstance(item, Mapping)
            ),
            previous_release_id=str(raw.get("previous_release_id") or ""),
            status=_release_status(raw.get("status")),
            metadata=(
                dict(metadata_raw)
                if isinstance(metadata_raw, Mapping) else {}
            ),
        )


class SkillReleaseStore:
    """Append-only Skill release ledger with complete package rollback."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        path: Optional[Path] = None,
        redactor: Optional[SecretRedactor] = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.path = (
            Path(path)
            if path is not None
            else _layout(self.workspace_root).skill_releases
        )
        self.redactor = redactor
        self.package_root = self.path.parent / "packages"
        self.last_error = ""

    def record(
        self,
        skill: Skill,
        *,
        status: SkillReleaseStatus | str = SkillReleaseStatus.PUBLISHED,
        actor: str = "",
        evidence: Optional[Mapping[str, object]] = None,
    ) -> SkillReleaseManifest:
        body = _read_skill_document(skill)
        package = build_skill_package_manifest(
            skill.directory,
            skill.skill_file,
        )
        _reject_secret_package_files(skill, package)
        snapshot_id = self._snapshot_package(skill, package)
        existing = self.list(skill.name)
        created_at = time.time()
        release = SkillReleaseManifest(
            release_id=(
                f"{skill.name}-{int(created_at * 1000)}-"
                f"{uuid.uuid4().hex[:8]}"
            ),
            name=skill.name,
            version=skill.version or package.digest[:12],
            source=skill.source,
            scope=_skill_scope(skill),
            digest=package.digest,
            created_at=created_at,
            skill_markdown=body,
            package_snapshot_id=snapshot_id,
            package_files=tuple(
                item.to_dict() for item in package.files),
            previous_release_id=existing[0].release_id if existing else "",
            status=status,
            metadata={
                "owner": skill.owner,
                "applicability": skill.applicability,
                "required_tools": list(skill.required_tools),
                "required_permissions": list(skill.required_permissions),
                "required_environment": list(skill.required_environment),
                "acceptance_contract": list(skill.acceptance_contract),
                "dependencies": list(skill.dependencies),
                "tests": list(skill.tests),
                "supported_models": list(skill.supported_models),
                "release_ready": skill.release_ready,
                "release_actor": str(actor or ""),
                "release_evidence": dict(evidence or {}),
                "package_digest": package.digest,
                "package_file_count": len(package.files),
                "package_total_bytes": package.total_bytes,
                "excluded_paths": list(package.excluded_paths),
            },
        )
        if not self._append(release):
            raise SkillError(f"无法写入 Skill release ledger: {self.last_error}")
        return release

    def transition(
        self,
        skill: Skill,
        status: SkillReleaseStatus | str,
        *,
        actor: str = "",
        evidence: Optional[Mapping[str, object]] = None,
    ) -> SkillReleaseManifest:
        target = SkillReleaseStatus(status)
        if (
            target is SkillReleaseStatus.PUBLISHED
            and not skill.release_ready
        ):
            raise SkillError(
                "Skill 未满足发布条件：需要 owner/version/applicability/"
                "required-tools/tests/acceptance-contract")
        return self.record(
            skill,
            status=target,
            actor=actor,
            evidence=evidence,
        )

    def list(self, name: str = "", *, limit: int = 100) -> tuple[SkillReleaseManifest, ...]:
        records = self._load()
        if name:
            records = [item for item in records if item.name == name]
        records.sort(key=lambda item: item.created_at, reverse=True)
        return tuple(records[:max(1, int(limit))])

    def rollback(
        self,
        skill: Skill,
        release_id: str = "",
    ) -> SkillReleaseManifest:
        records = list(self.list(skill.name))
        if not records:
            raise SkillError(f"Skill {skill.name!r} 没有 release 记录")
        target: Optional[SkillReleaseManifest] = None
        if release_id:
            target = next(
                (item for item in records if item.release_id == release_id),
                None,
            )
        else:
            try:
                current = build_skill_package_manifest(
                    skill.directory,
                    skill.skill_file,
                ).digest
            except OSError as exc:
                raise SkillError(
                    f"读取 Skill package 失败: {exc}") from exc
            if records[0].digest == current and len(records) > 1:
                target = records[1]
            else:
                target = records[0]
        if target is None:
            raise SkillError(f"找不到 Skill release: {release_id}")
        if target.package_snapshot_id:
            self._restore_package(skill, target)
        else:
            _write_skill_document(skill, target.skill_markdown)
        return target

    def _snapshot_package(
        self,
        skill: Skill,
        package: SkillPackageManifest,
    ) -> str:
        target = self.package_root / package.digest
        if target.is_dir():
            try:
                existing = build_skill_package_manifest(
                    target,
                    target / "SKILL.md",
                )
            except OSError as exc:
                raise SkillError(
                    f"Skill package snapshot 不可读: {exc}") from exc
            if existing.digest != package.digest:
                raise SkillError(
                    "Skill package snapshot 摘要不匹配: "
                    f"{package.digest}")
            return package.digest
        self.package_root.mkdir(parents=True, exist_ok=True)
        temporary = self.package_root / (
            f".{package.digest}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            for entry in package.files:
                source = skill.directory / entry.path
                destination = temporary / entry.path
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
                try:
                    os.chmod(destination, entry.mode)
                except OSError:
                    pass
            try:
                os.replace(temporary, target)
            except OSError:
                if not target.is_dir():
                    raise
        except OSError as exc:
            shutil.rmtree(temporary, ignore_errors=True)
            raise SkillError(
                f"无法保存 Skill package snapshot: {exc}") from exc
        return package.digest

    def _restore_package(
        self,
        skill: Skill,
        release: SkillReleaseManifest,
    ) -> None:
        snapshot = self.package_root / release.package_snapshot_id
        if not snapshot.is_dir():
            raise SkillError(
                f"Skill package snapshot 不存在: "
                f"{release.package_snapshot_id}")
        root = skill.directory.resolve()
        parent = root.parent
        temporary = parent / (
            f".{root.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.restore")
        backup = parent / (
            f".{root.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.backup")
        shutil.copytree(
            snapshot,
            temporary,
            dirs_exist_ok=False,
            copy_function=shutil.copy2,
        )
        moved_original = False
        try:
            os.replace(root, backup)
            moved_original = True
            os.replace(temporary, root)
            for item in release.package_files:
                path = root / str(item.get("path") or "")
                mode = int(str(item.get("mode") or 0o600)) & 0o777
                if path.is_file():
                    os.chmod(path, mode)
            restored = build_skill_package_manifest(
                root,
                root / "SKILL.md",
            )
            if restored.digest != release.digest:
                raise SkillError("Skill package 回滚摘要不匹配")
        except Exception:
            if moved_original and root.exists():
                shutil.rmtree(root, ignore_errors=True)
            if moved_original and backup.exists():
                os.replace(backup, root)
            shutil.rmtree(temporary, ignore_errors=True)
            raise
        shutil.rmtree(backup, ignore_errors=True)

    def _append(self, release: SkillReleaseManifest) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(
                release.as_dict(),
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
            if self.redactor is not None:
                line = self.redactor.redact(line)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except (OSError, TypeError, ValueError) as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            return False
        self.last_error = ""
        return True

    def _load(self) -> List[SkillReleaseManifest]:
        if not self.path.is_file():
            return []
        records: List[SkillReleaseManifest] = []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        latest: dict[str, SkillReleaseManifest] = {}
        for line in lines:
            try:
                raw = json.loads(line)
                release = SkillReleaseManifest.from_dict(raw)
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
            latest[release.release_id] = release
        records.extend(latest.values())
        return records


def _read_skill_document(skill: Skill) -> str:
    try:
        return skill.skill_file.read_text(encoding="utf-8")
    except OSError as exc:
        raise SkillError(f"读取 SKILL.md 失败: {exc}") from exc


def _reject_secret_package_files(
    skill: Skill,
    package: SkillPackageManifest,
) -> None:
    for entry in package.files:
        if classify_secret_path(
            skill.directory / entry.path,
            skill.directory,
        ) is not None:
            raise SkillError(
                f"Skill package 包含敏感文件，拒绝发布: {entry.path}")


def _write_skill_document(skill: Skill, content: str) -> None:
    target = skill.skill_file.resolve()
    root = skill.directory.resolve()
    if root not in target.parents:
        raise SkillError("拒绝写回 Skill 目录之外的 SKILL.md")
    temporary = target.with_suffix(".md.tmp")
    try:
        temporary.write_text(content, encoding="utf-8")
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        temporary.replace(target)
    except OSError as exc:
        raise SkillError(f"回滚 SKILL.md 失败: {exc}") from exc


def _skill_scope(skill: Skill) -> str:
    source = skill.source.lower()
    if source.startswith("project:"):
        return "project"
    if source.startswith("global:") or source.startswith("builtin:"):
        return "user"
    if source.startswith("plugin:"):
        return "plugin"
    return "custom"


def _release_status(value: object) -> SkillReleaseStatus:
    if isinstance(value, SkillReleaseStatus):
        return value
    normalized = str(value or SkillReleaseStatus.PUBLISHED.value).lower()
    if normalized == "released":
        normalized = SkillReleaseStatus.PUBLISHED.value
    return SkillReleaseStatus(normalized)


__all__ = [
    "SKILL_RELEASE_VERSION",
    "SkillReleaseManifest",
    "SkillReleaseStatus",
    "SkillReleaseStore",
]


def _layout(root: Path) -> WorkspaceLayout:
    return WorkspaceLayout.for_workspace(root)
