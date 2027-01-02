"""检查点与回滚：每轮对话的文件快照安全网。

设计：
- CheckpointManager 是事件总线的旁路订阅者（内核与工具层零改动）：
  · RunStarted      → 开启一个检查组（label = 用户输入预览，turn_id 关联）
  · ToolCallStarted → write_file/edit_file 的目标文件在首次修改前快照
  · RunFinished/RunCancelled → 关组；空组（本轮没改文件）直接丢弃
- 快照落盘 <workspace>/.krelcode/checkpoints/NNNN-<ts>/：
  meta.json（turn_id/label/时间/文件清单）+ files/ 下的原始字节备份
- undo_last()：回退最近一组；restore_turns()：按 turn 边界批量逆序恢复
- 跨重启：构造时扫描 checkpoints 目录重建组栈；meta 中的 turn_id 一并恢复

已知边界：run_command 对文件的修改无法追踪（命令内容不可静态分析）。
"""

from __future__ import annotations

from krelcode.core.layout import CHECKPOINTS_SUBDIR, WORKSPACE_DIRNAME, WorkspaceLayout
import json
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from krelcode.core.events import EventBus, RunCancelled, RunFinished, RunStarted, ToolCallStarted
from krelcode.core.events import AgentEvent

TRACKED_WRITE_TOOLS = {"write_file", "edit_file"}
LABEL_MAX_CHARS = 60
CHECKPOINT_DIRNAME = Path(WORKSPACE_DIRNAME) / CHECKPOINTS_SUBDIR


class CheckpointRestoreError(RuntimeError):
    """检查点无法安全完整恢复；调用方应在修改会话前终止 rewind。"""


@dataclass
class FileRecord:
    rel: str            # 相对工作区的路径
    existed: bool       # 快照时文件是否已存在（False=本轮新建，undo 应删除）
    backup: str         # 备份文件名（existed=False 时无备份）


@dataclass
class CheckpointGroup:
    seq: int
    dir: Path
    label: str
    ts: float
    files: List[FileRecord] = field(default_factory=list)
    closed: bool = False
    turn_id: str = ""
    session_id: str = ""


@dataclass(frozen=True)
class UndoResult:
    label: str
    restored: List[str]   # 还原为原内容的文件
    deleted: List[str]    # 删除的本轮新建文件


@dataclass(frozen=True)
class RestoreTurnsResult:
    groups: int
    labels: Tuple[str, ...]
    restored: Tuple[str, ...]
    deleted: Tuple[str, ...]


@dataclass(frozen=True)
class _RestoreOperation:
    record: FileRecord
    target: Path
    content: Optional[bytes]  # None 表示恢复后该路径应不存在


class CheckpointManager:
    def __init__(self, workspace_root: Path) -> None:
        self.root = Path(workspace_root).resolve()
        self.dir = self.root / CHECKPOINT_DIRNAME
        self._groups: List[CheckpointGroup] = []
        self._current: Optional[CheckpointGroup] = None
        self._load_existing()

    # -- 事件接线 ----------------------------------------------------------------------

    def attach(self, bus: EventBus) -> None:
        bus.subscribe(self.on_event)

    def on_event(self, event: AgentEvent) -> None:
        if isinstance(event, RunStarted):
            self.begin_group(
                event.user_input,
                turn_id=event.turn_id,
                session_id=event.session_id,
            )
        elif isinstance(event, ToolCallStarted):
            if event.tool_call.name in TRACKED_WRITE_TOOLS:
                raw_path = event.tool_call.arguments.get("path")
                if isinstance(raw_path, str):
                    self.snapshot(raw_path)
        elif isinstance(event, (RunFinished, RunCancelled)):
            self.close_group()

    # -- 组生命周期 ---------------------------------------------------------------------

    def begin_group(
        self,
        label: str = "",
        *,
        turn_id: str = "",
        session_id: str = "",
    ) -> CheckpointGroup:
        if self._current is not None:
            self.close_group()  # 防御：上一组未关（如异常中断）
        seq = (self._groups[-1].seq + 1) if self._groups else 1
        stamp = time.strftime("%Y%m%d-%H%M%S")
        group = CheckpointGroup(
            seq=seq,
            dir=self.dir / f"{seq:04d}-{stamp}",
            label=label[:LABEL_MAX_CHARS],
            ts=time.time(),
            turn_id=turn_id,
            session_id=session_id,
        )
        self._groups.append(group)
        self._current = group
        return group

    def close_group(self) -> None:
        group = self._current
        if group is None:
            return
        self._current = None
        if not group.files:
            # 空组丢弃（本轮没有文件改动）；turn timeline 仍保留纯聊天轮。
            self._groups.remove(group)
            if group.dir.exists():
                shutil.rmtree(group.dir, ignore_errors=True)
            return
        group.closed = True
        self._write_meta(group)

    # -- 快照 ----------------------------------------------------------------------------

    def snapshot(self, raw_path: str) -> Optional[FileRecord]:
        """在当前组里快照一个文件（同组同文件只记第一次，保最原始版本）。"""
        group = self._current
        if group is None:
            return None
        target = self._resolve(raw_path)
        if target is None:
            return None  # 越界/非法路径：工具层自会拒绝，这里静默跳过
        rel = str(target.relative_to(self.root))
        if any(f.rel == rel for f in group.files):
            return None

        existed = target.is_file()
        backup_name = ""
        if existed:
            group.dir.joinpath("files").mkdir(parents=True, exist_ok=True)
            backup_name = f"{len(group.files):03d}-{target.name}"
            try:
                group.dir.joinpath("files", backup_name).write_bytes(target.read_bytes())
            except OSError:
                return None  # 备份失败则不记录（宁可不快照，不做半套）
        record = FileRecord(rel=rel, existed=existed, backup=backup_name)
        group.files.append(record)
        return record

    def _resolve(self, raw_path: str) -> Optional[Path]:
        """与工具层同规则：相对路径基于工作区，解析后必须仍在工作区内。"""
        try:
            candidate = Path(raw_path).expanduser()
            if not candidate.is_absolute():
                candidate = self.root / candidate
            resolved = candidate.resolve()
        except (OSError, ValueError):
            return None
        if resolved != self.root and self.root not in resolved.parents:
            return None
        return resolved

    # -- 回滚 ----------------------------------------------------------------------------

    def undo_last(self) -> Optional[UndoResult]:
        """弹出最近的已关闭组并恢复文件；无可回滚返回 None。"""
        closed = [g for g in self._groups if g.closed]
        if not closed:
            return None
        group = closed[-1]
        result = self._restore_groups([group], remove=True)
        return UndoResult(
            label=group.label,
            restored=list(result.restored),
            deleted=list(result.deleted),
        )

    def restore_turns(
        self,
        turn_ids: Sequence[str],
        *,
        session_id: str = "",
    ) -> RestoreTurnsResult:
        """恢复指定 turn 及其后所有文件检查点。

        调用方按“回到 turn N 开始前”传入 N..last 的 turn id。恢复严格按
        checkpoint seq 逆序执行，因此同一文件跨多轮修改会逐步退回边界版本。
        任一备份缺失/越界时先失败，不修改工作区。
        """
        wanted = {turn_id for turn_id in turn_ids if turn_id}
        if not wanted:
            return RestoreTurnsResult(0, (), (), ())
        groups = [
            g for g in self._groups
            if g.turn_id in wanted and g.session_id == session_id
        ]
        if not groups:
            return RestoreTurnsResult(0, (), (), ())
        if any(not group.closed for group in groups):
            raise CheckpointRestoreError("存在尚未关闭的检查点，拒绝回退")
        result = self._restore_groups(groups, remove=True)
        labels = tuple(group.label for group in sorted(groups, key=lambda g: g.seq))
        return RestoreTurnsResult(
            groups=len(groups),
            labels=labels,
            restored=result.restored,
            deleted=result.deleted,
        )

    def groups_for_turn(
        self,
        turn_id: str,
        *,
        session_id: str = "",
    ) -> List[CheckpointGroup]:
        if not turn_id:
            return []
        return [
            g for g in self._groups
            if g.turn_id == turn_id and g.session_id == session_id
        ]

    def _restore_groups(
        self,
        groups: Iterable[CheckpointGroup],
        *,
        remove: bool,
    ) -> RestoreTurnsResult:
        selected = sorted(groups, key=lambda g: g.seq, reverse=True)
        operations = self._prepare_operations(selected)
        originals = self._capture_originals(operations)
        restored: List[str] = []
        deleted: List[str] = []
        try:
            for operation in operations:
                if operation.content is None:
                    operation.target.unlink(missing_ok=True)
                    deleted.append(operation.record.rel)
                else:
                    operation.target.parent.mkdir(parents=True, exist_ok=True)
                    operation.target.write_bytes(operation.content)
                    restored.append(operation.record.rel)
        except OSError as exc:
            self._rollback_originals(originals)
            raise CheckpointRestoreError(f"文件恢复失败，已尝试回滚: {exc}") from exc

        if remove:
            selected_set = {id(group) for group in selected}
            self._groups[:] = [
                group for group in self._groups if id(group) not in selected_set]
            for group in selected:
                shutil.rmtree(group.dir, ignore_errors=True)
        labels = tuple(group.label for group in reversed(selected))
        return RestoreTurnsResult(
            groups=len(selected),
            labels=labels,
            restored=tuple(restored),
            deleted=tuple(deleted),
        )

    def _prepare_operations(
        self, groups: Sequence[CheckpointGroup],
    ) -> List[_RestoreOperation]:
        """预检全部路径和备份，再开始写；坏 meta 不得造成半回退。"""
        operations: List[_RestoreOperation] = []
        for group in groups:
            group_root = group.dir.resolve()
            for record in reversed(group.files):
                target = self._resolve(record.rel)
                if target is None:
                    raise CheckpointRestoreError(
                        f"检查点路径越界: {record.rel!r}")
                if target.exists() and not target.is_file():
                    raise CheckpointRestoreError(
                        f"恢复目标不是普通文件: {record.rel}")
                content: Optional[bytes] = None
                if record.existed:
                    if not record.backup:
                        raise CheckpointRestoreError(
                            f"检查点缺少备份名: {record.rel}")
                    backup = (group.dir / "files" / record.backup).resolve()
                    if group_root not in backup.parents or not backup.is_file():
                        raise CheckpointRestoreError(
                            f"检查点备份缺失或越界: {record.rel}")
                    try:
                        content = backup.read_bytes()
                    except OSError as exc:
                        raise CheckpointRestoreError(
                            f"无法读取检查点备份: {record.rel}: {exc}") from exc
                operations.append(_RestoreOperation(
                    record=record,
                    target=target,
                    content=content,
                ))
        return operations

    def _capture_originals(
        self, operations: Sequence[_RestoreOperation],
    ) -> Dict[Path, Optional[bytes]]:
        originals: Dict[Path, Optional[bytes]] = {}
        for operation in operations:
            if operation.target in originals:
                continue
            try:
                originals[operation.target] = (
                    operation.target.read_bytes()
                    if operation.target.is_file() else None)
            except OSError as exc:
                raise CheckpointRestoreError(
                    f"无法为回退创建安全快照: {operation.record.rel}: {exc}"
                ) from exc
        return originals

    @staticmethod
    def _rollback_originals(originals: Dict[Path, Optional[bytes]]) -> None:
        for target, content in originals.items():
            try:
                if content is None:
                    target.unlink(missing_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
            except OSError:
                pass

    def list_groups(self) -> List[str]:
        return [f"[{g.seq}] {g.label or '(无标签)'} · {len(g.files)} 个文件"
                for g in self._groups if g.closed]

    # -- 持久化 -----------------------------------------------------------------------------

    def _write_meta(self, group: CheckpointGroup) -> None:
        meta = {
            "seq": group.seq,
            "turn_id": group.turn_id,
            "session_id": group.session_id,
            "label": group.label,
            "ts": group.ts,
            "files": [
                {"rel": f.rel, "existed": f.existed, "backup": f.backup}
                for f in group.files
            ],
        }
        try:
            group.dir.mkdir(parents=True, exist_ok=True)
            (group.dir / "meta.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass

    def _load_existing(self) -> None:
        """重启后从磁盘重建组栈（按目录名排序 = 时间序）。"""
        if not self.dir.is_dir():
            return
        for group_dir in sorted(self.dir.iterdir()):
            meta_path = group_dir / "meta.json"
            if not meta_path.is_file():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                files = [
                    FileRecord(rel=f["rel"], existed=bool(f["existed"]),
                               backup=f.get("backup", ""))
                    for f in meta.get("files", [])
                ]
                if not files:
                    continue
                self._groups.append(CheckpointGroup(
                    seq=int(meta.get("seq", len(self._groups) + 1)),
                    dir=group_dir,
                    label=str(meta.get("label", "")),
                    ts=float(meta.get("ts", 0.0)),
                    files=files,
                    closed=True,
                    turn_id=str(meta.get("turn_id", "")),
                    session_id=str(meta.get("session_id", "")),
                ))
            except (OSError, json.JSONDecodeError, KeyError, ValueError, TypeError):
                continue  # 损坏的组跳过


def workspace_timeline_info(
    workspace_root: Path, session_id: str, timestamp: float,
) -> dict[str, object]:
    """Read-only workspace snapshot summary for the selected checkpoint."""
    layout = WorkspaceLayout.for_workspace(Path(workspace_root))
    manifests = layout.workspace_checkpoints / "manifests"
    records: list[dict[str, object]] = []
    if manifests.is_dir():
        for path in sorted(manifests.glob("*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(raw, Mapping):
                continue
            if session_id and raw.get("session_id") and raw.get("session_id") != session_id:
                continue
            if timestamp and float(str(raw.get("created_at") or 0.0)) > timestamp:
                continue
            records.append(dict(raw))
    if not records:
        return {}
    records.sort(key=lambda item: (float(str(item.get("created_at") or 0.0)),
                                   str(item.get("snapshot_id") or "")))
    latest = records[-1]
    previous = records[-2] if len(records) >= 2 else None
    raw_files = latest.get("files")
    files: Mapping[str, object] = raw_files if isinstance(raw_files, Mapping) else {}
    raw_prev = previous.get("files") if previous is not None else None
    prev_files: Mapping[str, object] = raw_prev if isinstance(raw_prev, Mapping) else {}
    def _digest_for(source: Mapping[str, object], key: str) -> object:
        item = source.get(key)
        return item.get("digest") if isinstance(item, Mapping) else None
    changed = [
        path for path in sorted(set(files) | set(prev_files))
        if _digest_for(files, path) != _digest_for(prev_files, path)
    ]
    raw_skipped = latest.get("skipped")
    return {
        "snapshot_id": latest.get("snapshot_id"),
        "created_at": latest.get("created_at"),
        "event": latest.get("event", ""), "phase": latest.get("phase", ""),
        "tool_name": latest.get("tool_name", ""),
        "workspace_digest": latest.get("workspace_digest"),
        "file_count": len(files), "changed_files": changed[:50],
        "changed_count": len(changed),
        "coverage": latest.get("coverage", "full"),
        "skipped_count": len(raw_skipped) if isinstance(raw_skipped, list) else 0,
        "restore_preview_available": True,
    }


# -- Session-level evolution checks (behavior consistency / context / drift / errors) --

def _sess_payload(event: Mapping[str, object]) -> Mapping[str, object]:
    raw = event.get("payload")
    return raw if isinstance(raw, Mapping) else {}


def _sess_tokens(text: str) -> set[str]:
    return {token for token in re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]", str(text or "").lower()) if token}


def _sess_goal(events: Sequence[Mapping[str, object]]) -> str:
    for event in events:
        if str(event.get("name") or "") != "run_started":
            continue
        payload = _sess_payload(event)
        for key in ("input", "user_input", "goal", "message", "text"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        app = payload.get("application")
        if isinstance(app, Mapping) and str(app.get("goal") or "").strip():
            return str(app.get("goal")).strip()
    return ""


def _sess_jaccard(left: set[str], right: set[str]) -> float:
    if not left and not right:
        return 1.0
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _sess_check(verdict: str, coverage: str, evidence: Sequence[str], detail: str = "", **metrics: object) -> dict[str, object]:
    return {"verdict": verdict, "coverage": coverage, "evidence": list(evidence)[:20], "detail": detail[:300], **metrics}


def _sess_overall(checks: Mapping[str, Mapping[str, object]]) -> tuple[str, str]:
    verdicts = [str(item.get("verdict") or "unknown") for item in checks.values()]
    coverages = {str(item.get("coverage") or "missing") for item in checks.values()}
    coverage = "missing" if coverages == {"missing"} else "full" if coverages == {"full"} else "partial"
    if "fail" in verdicts: return "fail", coverage
    if "warn" in verdicts: return "warn", coverage
    if "unknown" in verdicts: return "unknown", coverage
    return "pass", coverage


def _sess_run_facts(run: Mapping[str, object]) -> dict[str, Any]:
    events = run.get("events")
    ordered = sorted((e for e in (events if isinstance(events, Sequence) else []) if isinstance(e, Mapping)),
                     key=lambda e: int(str(e.get("sequence") or 0) or 0))
    names = [str(e.get("name") or "") for e in ordered]
    models: set[str] = set(); providers: set[str] = set(); tools: set[str] = set()
    tool_outcomes: dict[str, list[bool]] = {}
    policy_outcomes: dict[str, set[str]] = {}
    memory_events = 0; knowledge_events = 0; context_events = 0; dropped = 0; written = 0
    task_type = ""
    for event in ordered:
        name = str(event.get("name") or ""); payload = _sess_payload(event)
        if name == "run_started":
            workflow = payload.get("workflow")
            if isinstance(workflow, Mapping):
                task_type = str(workflow.get("task_type") or workflow.get("id") or "")
            task_type = task_type or str(payload.get("task_type") or "")
        elif name in {"llm_attempt_completed", "llm_response_received"}:
            model = str(payload.get("model") or "")
            provider = str(payload.get("provider") or "")
            if model: models.add(model)
            if provider: providers.add(provider)
        elif name == "tool_call_completed":
            call = payload.get("tool_call")
            call_map = call if isinstance(call, Mapping) else {}
            tool = str(call_map.get("name") or "")
            if tool:
                tools.add(tool)
                tool_outcomes.setdefault(tool, []).append(not bool(payload.get("is_error")))
        elif name == "tool_call_started":
            call = payload.get("tool_call")
            call_map = call if isinstance(call, Mapping) else {}
            tool = str(call_map.get("name") or "")
            if tool: tools.add(tool)
        elif name == "security_decision_recorded":
            security = payload.get("security")
            sec = security if isinstance(security, Mapping) else payload
            tool_call_id = str(payload.get("tool_call_id") or "")
            decision = str(sec.get("decision") or "").lower()
            if tool_call_id: policy_outcomes.setdefault(tool_call_id, set()).add(decision)
        elif name in {"memory_loaded", "memory_written", "memory_governance_changed"}:
            memory_events += 1
            if name == "memory_written": written += 1
        elif name == "knowledge_loaded":
            knowledge_events += 1
        elif name in {"context_manifest_created", "context_assembled", "context_compressed", "context_checkpoint"}:
            context_events += 1
            if name == "context_compressed": dropped += 1
        elif name in {"context_dropped", "context_warning"}:
            dropped += 1
    return {
        "run_id": str(run.get("run_id") or ""), "started_at": float(str(run.get("started_at") or 0.0)),
        "goal": _sess_goal(ordered), "task_type": task_type,
        "models": models, "providers": providers, "tools": tools,
        "tool_outcomes": tool_outcomes, "policy_outcomes": policy_outcomes,
        "memory_events": memory_events, "knowledge_events": knowledge_events,
        "context_events": context_events, "context_dropped": dropped, "memory_written": written,
        "metrics": run.get("metrics") if isinstance(run.get("metrics"), Mapping) else {},
        "report": run.get("report") if isinstance(run.get("report"), Mapping) else {},
        "events_count": len(ordered),
    }


def build_session_evolution_checks(session_id: str, runs: Sequence[Mapping[str, object]]) -> dict[str, object]:
    facts: list[dict[str, Any]] = sorted((_sess_run_facts(run) for run in runs),
                                         key=lambda x: (float(str(x.get("started_at") or 0.0)), str(x.get("run_id") or "")))
    evidence = [f"run:{item['run_id']}" for item in facts]
    # 1) behavior consistency
    models: set[str] = set(); providers: set[str] = set()
    for item in facts:
        models.update(item["models"]); providers.update(item["providers"])
    tool_sets: list[set[str]] = [set(item["tools"]) for item in facts if item["tools"]]
    tool_similarity = 1.0
    if len(tool_sets) >= 2:
        vals = []
        for i in range(len(tool_sets)):
            for j in range(i + 1, len(tool_sets)):
                vals.append(_sess_jaccard(tool_sets[i], tool_sets[j]))
        tool_similarity = sum(vals) / len(vals) if vals else 1.0
    all_tools: set[str] = set()
    for tool_set in tool_sets: all_tools.update(tool_set)
    inconsistent_tools = sorted(
        tool for tool in all_tools if any(
            tool in item["tool_outcomes"] and len(set(item["tool_outcomes"][tool])) > 1 for item in facts))
    consistent_violations: list[str] = []
    if len(models) > 1: consistent_violations.append("model_route_changed")
    if len(providers) > 1: consistent_violations.append("provider_changed")
    if len(tool_sets) >= 2 and tool_similarity < 0.5: consistent_violations.append("tool_usage_shift")
    if inconsistent_tools: consistent_violations.append("inconsistent_tool_outcome")
    if not facts or (not models and not tool_sets):
        behavior_check = _sess_check("unknown", "missing", evidence, "no model/tool metadata across runs")
    elif consistent_violations:
        behavior_check = _sess_check("warn", "full", evidence, ",".join(consistent_violations),
                                     distinct_models=sorted(models), tool_similarity=round(tool_similarity, 2),
                                     inconsistent_tools=inconsistent_tools)
    else:
        behavior_check = _sess_check("pass", "full", evidence, "models/tools/outcomes consistent across runs",
                                     distinct_models=sorted(models), tool_similarity=round(tool_similarity, 2))
    # 2) context forgetting
    context_issues: list[str] = []; repeated_without_context = 0; missing_context_runs = 0
    prior_goals: list[set[str]] = []
    for item in facts:
        has_context = bool(item["memory_events"] or item["knowledge_events"] or item["context_events"])
        if item["context_dropped"]:
            context_issues.append(f"context_dropped:{item['run_id']}")
        goal_tokens = _sess_tokens(str(item["goal"] or ""))
        if prior_goals and goal_tokens and not has_context:
            if any(_sess_jaccard(goal_tokens, previous) >= 0.5 for previous in prior_goals):
                repeated_without_context += 1
                context_issues.append(f"repeated_goal_without_context:{item['run_id']}")
        if not has_context:
            missing_context_runs += 1
        if goal_tokens: prior_goals.append(goal_tokens)
    if any(item["memory_events"] or item["knowledge_events"] or item["context_events"] for item in facts) and missing_context_runs:
        context_issues.append(f"context_injection_missing:{missing_context_runs}_runs")
    if not facts or not any(item["events_count"] for item in facts):
        context_check = _sess_check("unknown", "missing", evidence, "no context/memory events recorded")
    elif repeated_without_context:
        context_check = _sess_check("fail", "partial", evidence, ",".join(context_issues[:8]),
                                    missing_context_runs=missing_context_runs, repeated_without_context=repeated_without_context)
    elif context_issues:
        context_check = _sess_check("warn", "partial", evidence, ",".join(context_issues[:8]),
                                    missing_context_runs=missing_context_runs, repeated_without_context=repeated_without_context)
    else:
        context_check = _sess_check("pass", "full", evidence, "context/memory injection present across runs",
                                    missing_context_runs=0, repeated_without_context=0)
    # 3) goal drift
    goal_items = [(str(item["run_id"]), str(item["goal"] or ""), _sess_tokens(str(item["goal"] or ""))) for item in facts]
    goals = [item for item in goal_items if item[2]]
    drift_scores: list[float] = []; task_type_changes: list[str] = []
    for i in range(1, len(facts)):
        prev_type = str(facts[i - 1].get("task_type") or "")
        cur_type = str(facts[i].get("task_type") or "")
        if prev_type and cur_type and prev_type != cur_type:
            task_type_changes.append(f"{facts[i - 1]['run_id']}->{facts[i]['run_id']}:{prev_type}->{cur_type}")
    for i in range(1, len(goals)):
        drift_scores.append(round(_sess_jaccard(goals[i - 1][2], goals[i][2]), 3))
    min_similarity = min(drift_scores) if drift_scores else 1.0
    if len(goals) < 2:
        drift_check = _sess_check("unknown", "partial" if goals else "missing", evidence,
                                  "fewer than two recorded goals")
    elif min_similarity < 0.15 or task_type_changes:
        drift_check = _sess_check("fail" if min_similarity < 0.15 else "warn", "partial", evidence,
                                  ",".join(task_type_changes) or f"low goal similarity {min_similarity}",
                                  goal_similarities=drift_scores, task_type_changes=task_type_changes)
    elif min_similarity < 0.35:
        drift_check = _sess_check("warn", "partial", evidence, f"moderate goal shift {min_similarity}",
                                  goal_similarities=drift_scores, task_type_changes=task_type_changes)
    else:
        drift_check = _sess_check("pass", "full", evidence, "goals consistent across runs",
                                  goal_similarities=drift_scores, task_type_changes=task_type_changes)
    # 4) cumulative errors
    failed_flags: list[bool] = []; error_total = 0; constraint_total = 0; finding_total = 0
    failure_classes: dict[str, int] = {}; streak = 0; max_streak = 0
    for item in facts:
        metrics = item["metrics"]; report = item["report"]
        failed = not bool(metrics.get("run_succeeded"))
        failed_flags.append(failed)
        streak = streak + 1 if failed else 0
        max_streak = max(max_streak, streak)
        error_total += int(str(metrics.get("error_events") or 0))
        constraint_total += int(str(metrics.get("constraint_violations") or 0))
        findings = report.get("collaboration_findings")
        finding_total += len(findings) if isinstance(findings, list) else 0
        for item_c in report.get("root_cause_candidates", []) if isinstance(report.get("root_cause_candidates"), list) else []:
            if isinstance(item_c, Mapping):
                cls = str(item_c.get("failure_class") or "")
                if cls: failure_classes[cls] = failure_classes.get(cls, 0) + 1
    repeated_classes = {k: v for k, v in failure_classes.items() if v >= 2}
    failed_runs = sum(failed_flags)
    if not facts:
        error_check = _sess_check("unknown", "missing", [], "no runs available")
    elif max_streak >= 3 or any(v >= 3 for v in failure_classes.values()):
        error_check = _sess_check("fail", "full", evidence, f"failure_streak={max_streak}, repeated failure classes",
                                  failed_runs=failed_runs, error_total=error_total, constraint_total=constraint_total,
                                  max_failure_streak=max_streak, repeated_failure_classes=repeated_classes)
    elif max_streak >= 2 or repeated_classes or failed_runs > 0 or error_total > 0 or constraint_total > 0 or finding_total > 0:
        error_check = _sess_check("warn", "full", evidence,
                                  f"failed_runs={failed_runs}, errors={error_total}, constraints={constraint_total}",
                                  failed_runs=failed_runs, error_total=error_total, constraint_total=constraint_total,
                                  max_failure_streak=max_streak, repeated_failure_classes=repeated_classes)
    else:
        error_check = _sess_check("pass", "full", evidence, "no cumulative failures/errors",
                                  failed_runs=0, error_total=0, constraint_total=0,
                                  max_failure_streak=0, repeated_failure_classes={})
    checks = {"behavior_consistency": behavior_check, "context_forgetting": context_check,
              "goal_drift": drift_check, "cumulative_errors": error_check}
    verdict, coverage = _sess_overall(checks)
    return {"session_id": session_id, "checks": checks, "verdict": verdict, "coverage": coverage}


def aggregate_judge_reports(
    run_id: str,
    reports: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    """Aggregate multi-provider Judge reports into consensus/disputed findings."""
    valid = [report for report in reports if isinstance(report, Mapping)]
    provider_count = len(valid)
    threshold = max(1, (provider_count // 2) + 1)
    finding_groups: dict[tuple[str, int, str], dict[str, Any]] = {}
    root_groups: dict[tuple[str, int], dict[str, Any]] = {}
    providers: list[str] = []
    for report in valid:
        provider = str(report.get("provider") or "provider")
        providers.append(provider)
        raw_findings = report.get("findings")
        findings_items = raw_findings if isinstance(raw_findings, list) else []
        for finding in findings_items:
            if not isinstance(finding, Mapping):
                continue
            mode = str(finding.get("mode") or "")
            if not mode:
                continue
            seq = int(str(finding.get("sequence") or 0) or 0)
            key = (mode, seq, str(finding.get("span_id") or ""))
            group = finding_groups.setdefault(key, {
                "mode": mode, "sequence": seq, "span_id": str(finding.get("span_id") or ""),
                "providers": set(), "confidences": [], "evidence_refs": set(), "rationales": []})
            group["providers"].add(provider) 
            try:
                conf = max(0.0, min(1.0, float(str(finding.get("confidence", 0.5)))))
            except ValueError:
                conf = 0.5
            group["confidences"].append(conf) 
            refs = finding.get("evidence_refs")
            if isinstance(refs, list):
                group["evidence_refs"].update(str(ref) for ref in refs) 
            rationale = str(finding.get("rationale") or "")
            if rationale:
                group["rationales"].append(rationale[:300]) 
        raw_ranked = report.get("ranked_root_causes")
        ranked_items = raw_ranked if isinstance(raw_ranked, list) else []
        for item in ranked_items:
            if not isinstance(item, Mapping):
                continue
            mode = str(item.get("mode") or "")
            if not mode:
                continue
            seq = int(str(item.get("sequence") or 0) or 0)
            group = root_groups.setdefault((mode, seq), {
                "mode": mode, "sequence": seq, "providers": set(),
                "confidence": [], "evidence_refs": set(), "reasons": []})
            group["providers"].add(provider) 
            try:
                conf = max(0.0, min(1.0, float(str(item.get("confidence", 0.5)))))
            except ValueError:
                conf = 0.5
            group["confidence"].append(conf) 
            refs = item.get("evidence_refs")
            if isinstance(refs, list):
                group["evidence_refs"].update(str(ref) for ref in refs) 
            reason = str(item.get("reason") or "")
            if reason:
                group["reasons"].append(reason[:300]) 
    consensus: list[dict[str, object]] = []
    disputed: list[dict[str, object]] = []
    for group in finding_groups.values():
        prov = group["providers"]; confs = group["confidences"]
        entry = {
            "mode": group["mode"], "sequence": group["sequence"], "span_id": group["span_id"],
            "providers": sorted(prov), "agreement": round(len(prov) / provider_count, 3) if provider_count else 0.0,
            "avg_confidence": round(sum(confs) / len(confs), 3) if confs else 0.0,
            "evidence_refs": sorted(group["evidence_refs"]),
            "rationales": list(group["rationales"])[:3],
            "authoritative": False, "derived": True,
        }
        (consensus if len(prov) >= threshold else disputed).append(entry)
    ranked: list[dict[str, object]] = []
    for group in root_groups.values():
        prov = group["providers"]; confs = group["confidence"]
        ranked.append({
            "mode": group["mode"], "sequence": group["sequence"],
            "providers": sorted(prov), "agreement": round(len(prov) / provider_count, 3) if provider_count else 0.0,
            "avg_confidence": round(sum(confs) / len(confs), 3) if confs else 0.0,
            "evidence_refs": sorted(group["evidence_refs"]), "reasons": list(group["reasons"])[:3],
        })
    ranked.sort(key=lambda item: (-float(str(item.get("agreement") or 0)), -float(str(item.get("avg_confidence") or 0))))
    return {
        "schema": "multi-judge-consensus-v1", "run_id": run_id,
        "provider_count": provider_count, "providers": sorted(set(providers)),
        "consensus_threshold": threshold,
        "consensus_findings": sorted(consensus, key=lambda x: (-float(str(x.get("agreement") or 0)), int(str(x.get("sequence") or 0)))),
        "disputed_findings": disputed,
        "ranked_root_causes": ranked[:20],
        "unanimous": bool(provider_count > 0 and not disputed), "blocking": False, "can_block_repair": False,
        "authority_scope": "advisory_only", "deterministic_verdicts_unchanged": True,
        "provenance": {"authoritative": False, "derived": True, "lossy": True, "synthesized": True, "non_blocking": True},
        "view": {"view_kind": "derived", "schema_version": "multi-judge-consensus-v1",
                 "source": "multi_judge_aggregation", "canonical_source": "observability_events",
                 "derived": True, "lossy": True, "authoritative": False,
                 "truncated": False, "event_cursor": 0, "event_count": provider_count,
                 "filters": {"run_id": run_id}},
    }
