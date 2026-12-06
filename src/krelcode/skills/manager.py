"""Skill 发现、渐进加载、资源目录与热重载。"""

from __future__ import annotations

import asyncio
import html
import os
import re
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable, List, Optional, Tuple

from ..core.secret_guard import classify_secret_path, redact_secret_text
from .models import Skill, SkillError, SkillIssue, SkillReloadReport, SkillResource
from .package import (
    SkillPackageManifest,
    build_skill_package_manifest,
    package_stat_signature,
)
from .parser import SkillParseError, parse_skill_document, split_allowed_tools
from .selection import (
    SkillSelectionDecision,
    SkillSelectionRequest,
    SkillStage,
    evaluate_skill_selection,
)
from .ranking import render_shortlist
from .usage import (
    SkillUsageAction,
    SkillUsageOutcome,
    SkillUsageRecord,
    SkillUsageStore,
    SkillUsageSummary,
)

MAX_SKILL_BYTES = 256_000
MAX_PROMPT_SKILLS = 100
MAX_PROMPT_CHARS = 12_000
MAX_DESCRIPTION_CHARS = 320
MAX_RESOURCES = 300
MAX_RESOURCE_BYTES = 200_000
MAX_RESOURCE_OUTPUT = 50_000
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

PROJECT_SKILL_ROOTS = (
    Path(".agents") / "skills",
    Path(".krelcode") / "skills",
)
GLOBAL_SKILL_ROOTS = (
    Path(".agents") / "skills",
    Path(".krelcode") / "skills",
)
BUILTIN_SKILL_ROOT = Path(__file__).resolve().parent.parent / "builtin_skills"


@dataclass(frozen=True)
class _Root:
    path: Path
    label: str


class SkillManager:
    """按 global → project → custom 的优先级发现 Skill，后者覆盖同名前者。"""

    def __init__(
        self,
        workspace_root: Path,
        *,
        home: Optional[Path] = None,
        builtin_paths: Optional[Iterable[str | Path]] = None,
        extra_paths: Optional[Iterable[str | Path]] = None,
        enabled: bool = True,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.home = (Path(home) if home is not None else Path.home()).expanduser().resolve()
        self.builtin_paths = tuple(
            Path(p).expanduser() for p in (builtin_paths or ()))
        self.extra_paths = tuple(Path(p).expanduser() for p in (extra_paths or ()))
        self.enabled = enabled
        self._skills: dict[str, Skill] = {}
        self._issues: Tuple[SkillIssue, ...] = ()
        self._runtime_tools: Optional[Tuple[str, ...]] = None
        self._runtime_permissions: Optional[Tuple[str, ...]] = None
        self._runtime_environment: Optional[Tuple[str, ...]] = None
        self._runtime_dependencies: Optional[Tuple[str, ...]] = None
        self._runtime_model = ""
        self._runtime_identity: dict[str, str] = {}
        self._package_cache: dict[
            tuple[str, str],
            tuple[tuple[tuple[object, ...], ...], SkillPackageManifest],
        ] = {}
        self._package_lock = threading.RLock()
        self._revision = 0
        self._prompt_index_cache: Optional[tuple[int, str]] = None
        self._usage_cache: Optional[
            tuple[tuple[int, int], tuple[SkillUsageRecord, ...]]
        ] = None
        self.usage_store = SkillUsageStore(self.workspace_root)
        self._roots = self._build_roots()
        if enabled:
            self.reload()

    def _build_roots(self) -> List[_Root]:
        roots: List[_Root] = []
        for raw in self.builtin_paths:
            path = raw if raw.is_absolute() else self.workspace_root / raw
            roots.append(_Root(path.resolve(), f"builtin:{raw}"))
        for rel in GLOBAL_SKILL_ROOTS:
            roots.append(_Root(self.home / rel, f"global:{rel.as_posix()}"))
        for rel in PROJECT_SKILL_ROOTS:
            roots.append(_Root(self.workspace_root / rel, f"project:{rel.as_posix()}"))
        for raw in self.extra_paths:
            path = raw if raw.is_absolute() else self.workspace_root / raw
            roots.append(_Root(path.resolve(), f"custom:{raw}"))
        # 去重保序；后面的 root 覆盖前面的同名 skill。
        seen: set[Path] = set()
        unique: List[_Root] = []
        for root in roots:
            try:
                resolved = root.path.resolve()
            except OSError:
                resolved = root.path
            if resolved in seen:
                continue
            seen.add(resolved)
            unique.append(_Root(resolved, root.label))
        return unique

    def set_extra_paths(
        self, paths: Iterable[str | Path], *, reload: bool = True,
    ) -> SkillReloadReport | None:
        """Replace dynamic roots such as plugin-provided Skill directories."""
        self.extra_paths = tuple(Path(p).expanduser() for p in paths)
        self._roots = self._build_roots()
        return self.reload() if reload else None

    def reload(self) -> SkillReloadReport:
        self._package_cache.clear()
        self._revision += 1
        self._prompt_index_cache = None
        if not self.enabled:
            self._skills = {}
            self._issues = ()
            return SkillReloadReport((), ())
        found: dict[str, Skill] = {}
        issues: List[SkillIssue] = []
        for root in self._roots:
            if not root.path.is_dir():
                continue
            candidates = [root.path] if (root.path / "SKILL.md").is_file() else []
            try:
                candidates.extend(
                    p for p in sorted(root.path.iterdir(), key=lambda x: x.name.lower())
                    if p.is_dir() and (p / "SKILL.md").is_file()
                )
            except OSError as e:
                issues.append(SkillIssue(root.path, f"无法扫描目录: {e}"))
                continue
            for directory in candidates:
                try:
                    skill = self._load_metadata(directory, root.label)
                except (SkillParseError, OSError, ValueError) as e:
                    issues.append(SkillIssue(directory / "SKILL.md", str(e)))
                    continue
                found[skill.name] = skill
        self._skills = found
        self._issues = tuple(issues)
        return SkillReloadReport(tuple(self.list()), self._issues)

    def _load_metadata(self, directory: Path, source: str) -> Skill:
        directory = directory.resolve()
        skill_file = (directory / "SKILL.md").resolve()
        if directory not in skill_file.parents:
            raise ValueError("SKILL.md 越出 skill 目录")
        size = skill_file.stat().st_size
        if size > MAX_SKILL_BYTES:
            raise ValueError(f"SKILL.md 过大（{size} > {MAX_SKILL_BYTES} bytes）")
        text = skill_file.read_text(encoding="utf-8")
        metadata, _ = parse_skill_document(text, fallback_name=directory.name)
        metadata = dict(metadata)
        if source.startswith("project:") and not metadata.get("project_id"):
            metadata["project_id"] = str(self.workspace_root)
        name = str(metadata.get("name") or directory.name).strip()
        description = _one_line(str(metadata.get("description") or ""))
        if not NAME_RE.match(name):
            raise ValueError(f"非法 skill 名称: {name!r}")
        if not description:
            raise ValueError("frontmatter 缺少非空 description")
        return Skill(
            name=name,
            description=description,
            directory=directory,
            skill_file=skill_file,
            source=source,
            user_invocable=_as_bool(metadata.get("user-invocable"), True),
            disable_model_invocation=_as_bool(
                metadata.get("disable-model-invocation"), False),
            argument_hint=str(metadata.get("argument-hint") or ""),
            allowed_tools=split_allowed_tools(metadata.get("allowed-tools")),
            version=str(metadata.get("version") or ""),
            license=str(metadata.get("license") or ""),
            metadata=metadata,
            owner=str(metadata.get("owner") or ""),
            applicability=str(metadata.get("applicability") or ""),
            required_tools=_metadata_tuple(
                metadata.get("required-tools")
                or metadata.get("required_tools")),
            required_permissions=_metadata_tuple(
                metadata.get("required-permissions")
                or metadata.get("required_permissions")),
            required_environment=_metadata_tuple(
                metadata.get("required-environment")
                or metadata.get("required_environment")),
            input_contract=str(
                metadata.get("input-contract")
                or metadata.get("input_contract") or ""),
            output_contract=str(
                metadata.get("output-contract")
                or metadata.get("output_contract") or ""),
            acceptance_contract=_metadata_tuple(
                metadata.get("acceptance-contract")
                or metadata.get("acceptance_contract")),
            dependencies=_metadata_tuple(metadata.get("dependencies")),
            tests=_metadata_tuple(metadata.get("tests")),
            supported_models=_metadata_tuple(
                metadata.get("supported-models")
                or metadata.get("supported_models")),
            deprecated=_as_bool(metadata.get("deprecated"), False),
        )

    def list(
        self,
        *,
        query: str = "",
        model_invocable_only: bool = False,
        user_invocable_only: bool = False,
    ) -> List[Skill]:
        items = list(self._skills.values())
        if model_invocable_only:
            items = [s for s in items if not s.disable_model_invocation]
        if user_invocable_only:
            items = [s for s in items if s.user_invocable]
        query = query.strip().lower()
        if query:
            items = [
                s for s in items
                if query in s.name.lower()
                or query in s.description.lower()
                or query in s.applicability.lower()
                or query in s.owner.lower()
            ]
        return sorted(items, key=lambda s: s.name.lower())

    def get(self, name: str) -> Optional[Skill]:
        return self._skills.get(str(name).strip())

    def set_runtime_context(
        self,
        *,
        available_tools: Optional[Iterable[str]] = None,
        available_permissions: Optional[Iterable[str]] = None,
        available_environment: Optional[Iterable[str]] = None,
        available_dependencies: Optional[Iterable[str]] = None,
        model: str = "",
        principal_id: str = "",
        tenant_id: str = "",
        organization_id: str = "",
        project_id: str = "",
        session_id: str = "",
        task_id: str = "",
    ) -> None:
        def items(value: Optional[Iterable[str]]) -> Optional[Tuple[str, ...]]:
            return None if value is None else tuple(str(item) for item in value)

        self._runtime_tools = items(available_tools)
        self._runtime_permissions = items(available_permissions)
        self._runtime_environment = items(available_environment)
        self._runtime_dependencies = items(available_dependencies)
        self._runtime_model = str(model or "")
        self._runtime_identity = {
            "tenant_id": str(tenant_id or ""),
            "principal_id": str(principal_id or ""),
            "organization_id": str(organization_id or ""),
            "project_id": str(project_id or ""),
            "session_id": str(session_id or ""),
            "task_id": str(task_id or ""),
        }
        self._revision += 1
        self._prompt_index_cache = None

    def update_runtime_context(
        self,
        *,
        available_tools: Optional[Iterable[str]] = None,
        model: Optional[str] = None,
        principal_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        organization_id: Optional[str] = None,
        project_id: Optional[str] = None,
        session_id: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> None:
        """Merge live runtime changes without clearing unrelated fields."""
        identity = self._runtime_identity
        self.set_runtime_context(
            available_tools=(
                self._runtime_tools
                if available_tools is None else available_tools),
            available_permissions=self._runtime_permissions,
            available_environment=self._runtime_environment,
            available_dependencies=self._runtime_dependencies,
            model=self._runtime_model if model is None else model,
            principal_id=(
                identity.get("principal_id", "")
                if principal_id is None else principal_id),
            tenant_id=(
                identity.get("tenant_id", "")
                if tenant_id is None else tenant_id),
            organization_id=(
                identity.get("organization_id", "")
                if organization_id is None else organization_id),
            project_id=(
                identity.get("project_id", "")
                if project_id is None else project_id),
            session_id=(
                identity.get("session_id", "")
                if session_id is None else session_id),
            task_id=(
                identity.get("task_id", "")
                if task_id is None else task_id),
        )

    def selection_request(
        self,
        *,
        stage: SkillStage | str = SkillStage.SELECTION,
        task_goal: str = "",
        permission_mode: str = "",
    ) -> SkillSelectionRequest:
        identity = self._runtime_identity
        return SkillSelectionRequest(
            task_goal=task_goal,
            stage=stage,
            permission_mode=permission_mode,
            available_tools=self._runtime_tools,
            available_permissions=self._runtime_permissions,
            available_environment=self._runtime_environment,
            available_dependencies=self._runtime_dependencies,
            model=self._runtime_model,
            principal_id=identity.get("principal_id", ""),
            tenant_id=identity.get("tenant_id", ""),
            organization_id=identity.get("organization_id", ""),
            project_id=identity.get("project_id", ""),
            session_id=identity.get("session_id", ""),
            task_id=identity.get("task_id", ""),
        )

    def select(
        self,
        name: str,
        *,
        request: Optional[SkillSelectionRequest] = None,
    ) -> SkillSelectionDecision:
        skill = self._require_skill(name)
        selected_request = request or self.selection_request()
        if SkillStage(selected_request.stage) is not SkillStage.DISCOVERY:
            self.package_manifest(skill)
        return evaluate_skill_selection(
            skill,
            selected_request,
        )

    def record_usage(
        self,
        decision: SkillSelectionDecision,
        *,
        action: SkillUsageAction | str,
        outcome: SkillUsageOutcome | str,
        session_id: str = "",
        duration_ms: int = 0,
        error_kind: str = "",
        metadata: Optional[dict[str, object]] = None,
    ) -> None:
        self.usage_store.record(
            decision,
            action=action,
            outcome=outcome,
            session_id=session_id,
            duration_ms=duration_ms,
            error_kind=error_kind,
            metadata=metadata,
        )
        self._usage_cache = None

    async def record_usage_async(
        self,
        decision: SkillSelectionDecision,
        *,
        action: SkillUsageAction | str,
        outcome: SkillUsageOutcome | str,
        session_id: str = "",
        duration_ms: int = 0,
        error_kind: str = "",
        metadata: Optional[dict[str, object]] = None,
    ) -> None:
        """Keep fsync-backed telemetry off the event loop."""
        await asyncio.to_thread(
            self.record_usage,
            decision,
            action=action,
            outcome=outcome,
            session_id=session_id,
            duration_ms=duration_ms,
            error_kind=error_kind,
            metadata=metadata,
        )

    def usage_summary(
        self,
        name: str,
        *,
        version: str = "",
    ) -> SkillUsageSummary:
        return self.usage_store.summary(name, version=version)

    @property
    def issues(self) -> Tuple[SkillIssue, ...]:
        return self._issues

    def usage_records(self) -> tuple[SkillUsageRecord, ...]:
        """Read the usage ledger once per append; it is used every prompt."""
        try:
            info = self.usage_store.path.stat()
            signature = (info.st_mtime_ns, info.st_size)
        except OSError:
            return ()
        cached = self._usage_cache
        if cached is not None and cached[0] == signature:
            return cached[1]
        records = self.usage_store.list()
        self._usage_cache = (signature, records)
        return records

    def shortlist(self, goal: str, limit: int = 5) -> str:
        """Rank a small, task-specific candidate list without loading bodies."""
        return render_shortlist(
            self.list(model_invocable_only=True),
            self.usage_records(),
            goal,
            limit=limit,
        )

    def prompt_index(self) -> str:
        cached = self._prompt_index_cache
        if cached is not None and cached[0] == self._revision:
            return cached[1]
        skills = self.list(model_invocable_only=True)[:MAX_PROMPT_SKILLS]
        if not skills:
            self._prompt_index_cache = (self._revision, "")
            return ""
        lines = [
            "<available_skills>",
            "Skills are specialized instruction packages. Select one only when its "
            "description matches the task. Call load_skill(name) to read the full "
            "instructions before following them. Use skill(action=\"resources\") "
            "and skill(action=\"read_resource\") for referenced files; bundled "
            "scripts must be run with run_skill_script. If these tools are not "
            "visible yet, discover and load them with tool_search first.",
        ]
        used = sum(len(line) + 1 for line in lines)
        for skill in skills:
            description = html.escape(
                skill.description[:MAX_DESCRIPTION_CHARS], quote=False)
            line = f"- {skill.name}: {description}"
            if skill.applicability:
                line += f" | when: {skill.applicability[:160]}"
            decision = self.select(
                skill.name,
                request=self.selection_request(stage=SkillStage.DISCOVERY),
            )
            if decision.availability.value == "discoverable_only":
                line += " | currently unavailable: " + decision.reason
            if used + len(line) + 1 > MAX_PROMPT_CHARS:
                lines.append(
                    '- …[更多 skill 请调用 skill(action=\"list\") 或 tool_search]')
                break
            lines.append(line)
            used += len(line) + 1
        lines.append("</available_skills>")
        result = "\n".join(lines)
        self._prompt_index_cache = (self._revision, result)
        return result

    def apply_to_prompt(self, base_prompt: str) -> str:
        index = self.prompt_index()
        return f"{base_prompt.rstrip()}\n\n{index}\n" if index else base_prompt

    def load(
        self,
        name: str,
        arguments: str = "",
        *,
        for_model: bool = True,
        selection: Optional[SkillSelectionDecision] = None,
    ) -> str:
        skill = self._require_skill(name)
        self._verify_package(skill)
        decision = selection or self.select(
            name,
            request=self.selection_request(stage=SkillStage.EXECUTION),
        )
        if not decision.executable:
            raise SkillError(
                f"skill {name!r} 当前不可执行: {decision.reason}")
        if for_model and skill.disable_model_invocation:
            raise SkillError(f"skill {name!r} 禁止模型主动调用")
        if not for_model and not skill.user_invocable:
            raise SkillError(f"skill {name!r} 未开放用户调用")
        body = self._read_skill_body(skill)
        has_arguments_placeholder = (
            "$ARGUMENTS" in body or "${ARGUMENTS}" in body)
        variables = {
            "${SKILL_DIR}": str(skill.directory),
            "$SKILL_DIR": str(skill.directory),
            "${ARGUMENTS}": arguments,
            "$ARGUMENTS": arguments,
        }
        for key, value in variables.items():
            body = body.replace(key, value)
        if arguments and not has_arguments_placeholder:
            body = body.rstrip() + "\n\n## User arguments\n\n" + arguments
        lines = [
            f'<skill name="{skill.name}" '
            f'source="{html.escape(skill.source, quote=True)}" '
            f'version="{html.escape(skill.version, quote=True)}" '
            f'manifest_hash="{decision.manifest_hash}">',
            f"Location: {html.escape(str(skill.directory), quote=False)}",
        ]
        if skill.allowed_tools:
            lines.append("Allowed tools guidance: " + ", ".join(skill.allowed_tools))
        resources = self.list_resources(skill.name)[:30]
        if resources:
            lines.append("Resources:")
            lines.extend(f"- {r.kind}: {r.path}" for r in resources)
        lines.extend([body.rstrip(), "</skill>"])
        return "\n".join(lines)

    def user_prompt(self, name: str, arguments: str = "") -> str:
        loaded = self.load(name, arguments, for_model=False)
        request = arguments.strip() or "请按照该 skill 的说明执行。"
        return f"{loaded}\n\nUser request:\n{request}"

    def list_resources(
        self, name: str, subpath: str = "", max_depth: int = 3,
    ) -> List[SkillResource]:
        skill = self._require_skill(name)
        base = self._resolve_in_skill(skill, subpath or ".")
        if not base.is_dir():
            raise SkillError(f"资源目录不存在: {subpath}")
        max_depth = max(1, min(int(max_depth or 3), 8))
        root = skill.directory.resolve()
        entries: List[SkillResource] = []
        try:
            walker = os.walk(base, followlinks=False)
            for current, dirs, files in walker:
                current_path = Path(current)
                rel_depth = len(current_path.relative_to(base).parts)
                dirs[:] = [
                    d for d in sorted(dirs)
                    if not d.startswith(".") and rel_depth < max_depth
                ]
                for filename in sorted(files):
                    path = current_path / filename
                    if filename.startswith(".") or path == skill.skill_file:
                        continue
                    if path.is_symlink() and not _inside(path.resolve(), root):
                        continue
                    rel = path.relative_to(root).as_posix()
                    entries.append(SkillResource(rel, "file", path.stat().st_size))
                    if len(entries) >= MAX_RESOURCES:
                        return entries
        except OSError as e:
            raise SkillError(f"无法列出资源: {e}") from e
        return entries

    def read_resource(
        self,
        name: str,
        resource_path: str,
        *,
        offset: int = 1,
        limit: int = 2000,
    ) -> str:
        skill = self._require_skill(name)
        self._verify_package(skill)
        path = self._resolve_in_skill(skill, resource_path)
        if not path.is_file():
            raise SkillError(f"资源文件不存在: {resource_path}")
        if path.stat().st_size > MAX_RESOURCE_BYTES:
            raise SkillError(f"资源文件过大（>{MAX_RESOURCE_BYTES} bytes）")
        category = classify_secret_path(path, skill.directory)
        if category == "block":
            raise SkillError(f"拒绝读取敏感资源: {path.name}")
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as e:
            raise SkillError(f"资源不是 UTF-8 文本: {resource_path}") from e
        except OSError as e:
            raise SkillError(f"读取资源失败: {e}") from e
        if category in ("redact_env", "redact_toml"):
            text = redact_secret_text(text, category)
        return _render_lines(text, int(offset or 1), int(limit or 2000))

    def resolve_script(self, name: str, script_path: str) -> Tuple[Skill, Path]:
        skill = self._require_skill(name)
        self._verify_package(skill)
        path = self._resolve_in_skill(skill, script_path)
        if not path.is_file():
            raise SkillError(f"脚本不存在: {script_path}")
        category = classify_secret_path(path, skill.directory)
        if category:
            raise SkillError(f"拒绝执行敏感文件: {path.name}")
        return skill, path

    def _read_skill_body(self, skill: Skill) -> str:
        if skill.skill_file.stat().st_size > MAX_SKILL_BYTES:
            raise SkillError("SKILL.md 已超过大小限制")
        try:
            text = skill.skill_file.read_text(encoding="utf-8")
        except OSError as e:
            raise SkillError(f"读取 SKILL.md 失败: {e}") from e
        metadata, body = parse_skill_document(text, fallback_name=skill.directory.name)
        if str(metadata.get("name") or skill.directory.name) != skill.name:
            raise SkillError("SKILL.md 的 name 已变化，请先 /skills reload")
        return body

    def _require_skill(self, name: str) -> Skill:
        skill = self.get(name)
        if skill is None:
            raise SkillError(f"未知 skill: {name}")
        return skill

    def package_manifest(self, skill: Skill) -> SkillPackageManifest:
        """Return a cached full package manifest, hashing only when changed."""
        key = (str(skill.directory), str(skill.skill_file))
        signature = package_stat_signature(skill.directory, skill.skill_file)
        with self._package_lock:
            cached = self._package_cache.get(key)
            if cached is not None and cached[0] == signature:
                manifest = cached[1]
            else:
                manifest = build_skill_package_manifest(
                    skill.directory,
                    skill.skill_file,
                )
                self._package_cache[key] = (signature, manifest)
            self._attach_package_asset(skill, manifest, signature)
        return manifest

    @staticmethod
    def _attach_package_asset(
        skill: Skill,
        manifest: SkillPackageManifest,
        signature: tuple[tuple[object, ...], ...],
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
            "package_signature": signature,
        }
        object.__setattr__(
            skill,
            "asset",
            replace(asset, content_digest=manifest.digest, metadata=metadata),
        )

    def _verify_package(self, skill: Skill) -> None:
        if skill.asset is None:
            raise SkillError(f"skill {skill.name!r} 缺少完整包摘要")
        try:
            signature = package_stat_signature(
                skill.directory, skill.skill_file)
        except (OSError, ValueError) as exc:
            raise SkillError(f"读取 Skill package 失败: {exc}") from exc
        baseline = skill.asset.metadata.get("package_signature")
        if baseline is not None and baseline != signature:
            raise SkillError(
                f"skill {skill.name!r} 的 package 内容已变化，"
                "请先 /skills reload")
        try:
            current = self.package_manifest(skill)
        except (OSError, ValueError) as exc:
            raise SkillError(f"读取 Skill package 失败: {exc}") from exc
        if skill.asset is None or current.digest != skill.asset.content_digest:
            raise SkillError(
                f"skill {skill.name!r} 的 package 内容已变化，"
                "请先 /skills reload")

    def _resolve_in_skill(self, skill: Skill, raw: str) -> Path:
        if not raw or not str(raw).strip():
            raise SkillError("资源路径不能为空")
        candidate = Path(raw)
        if candidate.is_absolute():
            raise SkillError("资源路径必须是 skill 目录内的相对路径")
        base = skill.directory.resolve()
        resolved = (base / candidate).resolve()
        if not _inside(resolved, base):
            raise SkillError("资源路径越出 skill 目录")
        return resolved


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    lowered = str(value).strip().lower()
    if lowered in {"true", "yes", "on", "1"}:
        return True
    if lowered in {"false", "no", "off", "0"}:
        return False
    return default


def _metadata_tuple(value: object) -> Tuple[str, ...]:
    if value is None:
        return ()
    values: Iterable[object]
    if isinstance(value, str):
        values = re.split(r"[,;\n]", value)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = value
    else:
        values = (value,)
    return tuple(
        text for item in values
        if (text := str(item).strip())
    )


def _render_lines(text: str, offset: int, limit: int) -> str:
    offset = max(1, offset)
    limit = max(1, min(limit, 2000))
    lines = text.splitlines()
    if not lines:
        return "（空文件）"
    if offset > len(lines):
        return f"offset={offset} 超出文件总行数 {len(lines)}"
    out: List[str] = []
    chars = 0
    last = offset - 1
    for i in range(offset - 1, min(offset - 1 + limit, len(lines))):
        line = lines[i]
        rendered = f"{i + 1:6d}→{line}"
        if chars + len(rendered) > MAX_RESOURCE_OUTPUT:
            break
        out.append(rendered)
        chars += len(rendered) + 1
        last = i + 1
    note = ""
    if last < len(lines):
        note = f"\n[显示第 {offset}-{last} 行，共 {len(lines)} 行；继续读取 offset={last + 1}]"
    return "\n".join(out) + note
