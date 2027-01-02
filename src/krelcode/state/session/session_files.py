"""Session file discovery and history loading."""


import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence
from krelcode.core import context_events as _context_events
from krelcode.core import events as _events
from krelcode.core.layout import WorkspaceLayout
from krelcode.core.messages import HistoryRepairReport, Message, repair_history
from krelcode.core.codec import history_from_dicts, history_to_dicts
from krelcode.core.events import EventBus, AgentEvent
from krelcode.core.fsutils import ContentBlobStore
from krelcode.state.storage.event_log import LocalEventLog


def new_session_path(sessions_dir: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    suffix = uuid.uuid4().hex[:6]
    return sessions_dir / f"{stamp}-{os.getpid()}-{suffix}.jsonl"


def latest_session(sessions_dir: Path) -> Optional[Path]:
    files = sorted(sessions_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None


def load_history(path: Path) -> List[Message]:
    """从会话文件恢复历史：取最后一条 history 快照。

    兼容包装：新代码请用 :func:`load_history_report`，它会报告被跳过的
    损坏记录（静默跳过等于隐瞒"历史少了什么"）。
    """
    messages, _report = load_history_report(path)
    return messages


def load_history_report(
    path: Path,
    *,
    repair: bool = True,
) -> tuple[List[Message], HistoryRepairReport]:
    """恢复历史并修复协议尾部，返回 ``(messages, report)``。

    报告里同时包含两类事实：会话文件里无法解析的损坏记录数
    （``dropped_records``），以及尾部悬空的 tool call / tool 结果数。

    ``repair=False`` 时只**报告**要修什么，不改动返回的历史——doctor 需要
    看到"修复前"的协议状态，否则永远看不到需要修的场景。
    """
    target = Path(path)
    if target.suffix.lower() == ".json":
        return _load_native_history(target), HistoryRepairReport()
    last: Optional[List[Message]] = None
    skipped = 0
    with open(target, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                skipped += 1
                continue
            if record.get("type") == "history":
                try:
                    last = history_from_dicts(record.get("messages", []))
                except (TypeError, ValueError, KeyError):
                    skipped += 1
    messages = last or []
    repair_result = repair_history(messages if repair else list(messages))
    detail = list(repair_result.detail)
    if skipped:
        detail.append(f"跳过 {skipped} 条损坏记录")
    return messages, HistoryRepairReport(
        dropped_tool_calls=repair_result.dropped_tool_calls,
        dropped_tool_results=repair_result.dropped_tool_results,
        dropped_records=skipped,
        repaired=bool(repair_result.repaired or skipped),
        detail=tuple(detail),
    )


def load_branch_summaries(path: Path, *, limit: int = 3) -> List[str]:
    """Return the latest persisted branch summaries (oldest first)."""
    target = Path(path)
    if target.suffix.lower() == ".json":
        return []
    summaries: List[str] = []
    try:
        with target.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                record_type = record.get("type")
                if record_type == "branch_summary":
                    text = str(record.get("summary") or "").strip()
                elif (
                    record_type == "entry"
                    and record.get("kind") == "branch_summary"
                ):
                    payload = record.get("payload")
                    text = str(
                        (payload or {}).get("summary")
                        if isinstance(payload, dict) else ""
                    ).strip()
                else:
                    continue
                if text:
                    summaries.append(text)
    except OSError:
        return []
    return summaries[-max(1, int(limit)):]


def load_latest_context_checkpoint_id(path: Path) -> str:
    """Return the latest full-context checkpoint reference from a session."""
    checkpoint_id = ""
    if Path(path).suffix.lower() == ".json":
        return checkpoint_id
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if record.get("type") != "context_checkpoint":
                    continue
                candidate = str(record.get("checkpoint_id", "") or "")
                if candidate:
                    checkpoint_id = candidate
    except OSError:
        return ""
    return checkpoint_id


def _load_native_history(path: Path) -> List[Message]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(raw, dict) or raw.get("format") != "krelcode-session":
        return []
    messages = raw.get("messages")
    if not isinstance(messages, list):
        return []
    return history_from_dicts(messages)


def _now() -> float:
    return time.time()


# -- Time travel recorder / replay / fork planning -------------------------------------
# The recorder is a passive EventBus subscriber.  It writes an append-only,
# hash-chained per-session timeline with event facts, message deltas and
# side-effect metadata; it never mutates the loop or re-executes tools.

_SAFE_TOOLS = frozenset({
    "read_file", "list_files", "glob", "grep", "search", "workspace_stats",
    "git_status", "git_diff", "context", "memory_search", "memory_list",
})
_TIMELINE_TYPES = frozenset({
    "run_started", "step_started", "loop_phase", "llm_response", "llm_attempt",
    "tool_call", "tool_result", "approval_requested", "approval_resolved",
    "security_decision", "guardrail", "memory", "retrieval", "compaction",
    "context_checkpoint", "plan_updated", "task_state", "run_finished",
    "run_failed", "run_cancelled",
})


def _tt_digest(value: object) -> str:
    payload = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _safe_tt_name(value: str) -> str:
    safe = "".join(ch for ch in str(value or "") if ch.isalnum() or ch in "-_.")
    return safe.strip(".") or "session"


class TimeTravelRecorder:
    """Persist deterministic step records for one live session timeline."""

    def __init__(
        self,
        workspace_root: Path,
        get_history: Callable[[], Sequence[Message]],
        *,
        session_id_getter: Optional[Callable[[], str]] = None,
        session_id: str = "",
        redactor: Optional[Any] = None,
    ) -> None:
        self.layout = WorkspaceLayout.for_workspace(Path(workspace_root))
        self._get_history = get_history
        self._session_id_getter = session_id_getter
        self._session_id = session_id
        self._redactor = redactor
        self._logs: Dict[str, LocalEventLog] = {}
        self._unsubscribe: Optional[Callable[[], None]] = None
        self._turn_id = ""
        self._step = 0
        self._history_digests: list[str] = []
        self._content_blobs: Optional[ContentBlobStore] = None
        self.last_error = ""

    def attach(self, bus: EventBus) -> None:
        if self._unsubscribe is None:
            self._unsubscribe = bus.subscribe(self.on_event)

    def detach(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None

    def _resolved_session(self, event: AgentEvent) -> str:
        sid = str(getattr(event, "session_id", "") or "")
        if not sid and self._session_id_getter is not None:
            try:
                sid = str(self._session_id_getter() or "")
            except Exception:
                sid = ""
        if sid:
            self._session_id = sid
        return self._session_id or "session"

    def _log(self, session_id: str) -> LocalEventLog:
        safe = _safe_tt_name(session_id)
        existing = self._logs.get(safe)
        if existing is not None:
            return existing
        self.layout.time_travel.mkdir(parents=True, exist_ok=True)
        log = LocalEventLog(
            self.layout.time_travel / f"{safe}.jsonl",
            redactor=self._redactor,
        )
        self._logs[safe] = log
        return log

    def _redact_history(self, value: Any) -> Any:
        redactor = self._redactor
        if redactor is None:
            return value
        if isinstance(value, str):
            return redactor.redact(value)
        if isinstance(value, list):
            return [self._redact_history(item) for item in value]
        if isinstance(value, Mapping):
            return {key: self._redact_history(item) for key, item in value.items()}
        return value

    def _history_delta(self, record: dict[str, object]) -> None:
        try:
            raw = history_to_dicts(list(self._get_history()))
        except Exception:
            raw = []
        raw = [self._redact_history(dict(item)) for item in raw]
        digests = [_tt_digest(item) for item in raw]
        if len(digests) >= len(self._history_digests) and (
                digests[:len(self._history_digests)] == self._history_digests):
            added = raw[len(self._history_digests):]
            if added:
                record["history_added"] = added
        else:
            record["history_reset"] = raw
        self._history_digests = digests
        record["history_size"] = len(raw)
        record["history_digest"] = _tt_digest(raw)

    def _emit(
        self,
        event: AgentEvent,
        record_type: str,
        session_id: str,
        **fields: object,
    ) -> None:
        record: dict[str, object] = {
            "type": record_type,
            "ts": float(
                getattr(event, "observed_at", 0.0)
                or getattr(event, "source_timestamp", 0.0)
                or time.time()),
            "session_id": session_id,
            "turn_id": self._turn_id,
            "step": self._step,
            "trace_id": str(getattr(event, "trace_id", "") or ""),
            "span_id": str(getattr(event, "span_id", "") or ""),
            "source_event": type(event).__name__,
            **fields,
        }
        self._history_delta(record)
        try:
            log = self._log(session_id)
            log.append(
                record,
                event_type=record_type,
                session_id=session_id,
                turn_id=self._turn_id,
            )
            self.last_error = ""
        except (OSError, TypeError, ValueError) as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"

    async def on_event(self, event: AgentEvent) -> None:
        session_id = self._resolved_session(event)
        ev = _events
        if isinstance(event, ev.RunStarted):
            self._turn_id = str(event.turn_id or "")
            self._step = 0
            self._emit(
                event, "run_started", session_id,
                user_input=str(event.user_input or ""),
                task_id=str(event.task_id or ""),
            )
            return
        if isinstance(event, ev.StepStarted):
            self._step = max(0, int(event.step))
            self._emit(event, "step_started", session_id, step=self._step)
            return
        if isinstance(event, ev.LoopPhaseChanged):
            if getattr(event, "step", 0):
                self._step = max(0, int(event.step))
            self._emit(
                event, "loop_phase", session_id,
                phase=str(event.phase or ""),
                previous_phase=str(event.previous_phase or ""),
                reason=str(event.reason or "")[:300],
                step=self._step,
            )
            return
        if isinstance(event, ev.LLMResponseReceived):
            self._step = max(self._step, int(getattr(event, "step", 0) or 0))
            message_dict = history_to_dicts([event.message])[0]
            request_dicts = history_to_dicts(list(event.request_messages))
            tools = [
                str(dict(item).get("name") or "")
                for item in event.request_tools
                if isinstance(item, Mapping)
            ]
            self._emit(
                event, "llm_response", session_id,
                message=message_dict,
                output_digest=_tt_digest(message_dict),
                usage=dict(event.usage),
                call_id=str(event.call_id or ""),
                attempt_id=str(event.attempt_id or ""),
                provider=str(event.provider or ""),
                model=str(event.model or ""),
                request_digest=_tt_digest(request_dicts),
                request_message_count=len(request_dicts),
                request_tools=tools,
            )
            return
        if isinstance(event, ev.LLMAttemptCompleted):
            fields = {
                "call_id": str(event.call_id or ""),
                "attempt_id": str(event.attempt_id or ""),
                "attempt_index": int(event.attempt_index),
                "provider": str(event.provider or ""),
                "model": str(event.model or ""),
                "outcome": str(event.outcome or ""),
                "input_tokens": int(event.input_tokens),
                "output_tokens": int(event.output_tokens),
                "actual_cost_usd": float(event.actual_cost_usd),
                "error_kind": str(event.error_kind or ""),
                "recovery_action": str(event.recovery_action or ""),
                "termination": str(event.termination or ""),
                "committed": bool(event.committed),
                "execution_uncertain": bool(event.execution_uncertain),
                "started_at": float(event.started_at or 0.0),
                "finished_at": float(event.finished_at or 0.0),
            }
            if event.outcome not in {"completed", "success"} or event.attempt_index > 0:
                self._emit(event, "llm_attempt", session_id, **fields)
            return
        if isinstance(event, ev.ToolCallStarted):
            tool = event.tool_call
            self._emit(
                event, "tool_call", session_id,
                tool_call_id=str(tool.id or ""),
                tool_name=str(tool.name or ""),
                arguments=dict(tool.arguments or {}),
                arguments_digest=_tt_digest(dict(tool.arguments or {})),
            )
            return
        if isinstance(event, ev.ToolCallCompleted):
            tool = event.tool_call
            content = str(event.content or "")
            tool_fields: dict[str, object] = {
                "tool_call_id": str(tool.id or ""),
                "tool_name": str(tool.name or ""),
                "is_error": bool(event.is_error),
                "content_chars": len(content),
                "content_digest": _tt_digest(content),
                "full_content_digest": _tt_digest(str(event.full_content or content)),
                "execution": dict(event.execution or {}),
                "diagnostics": dict(event.diagnostics or {}),
            }
            if len(content) > 2_000:
                if self._content_blobs is None:
                    redact = getattr(self._redactor, "redact", None)
                    self._content_blobs = ContentBlobStore(
                        self.layout.time_travel / "blobs",
                        redactor=redact if callable(redact) else None)
                tool_fields["content"] = content[:500]
                tool_fields["content_ref"] = self._content_blobs.put_text(content)
                tool_fields["content_blob"] = True
            else:
                tool_fields["content"] = content[:20_000]
            self._emit(event, "tool_result", session_id, **tool_fields)
            return
        if isinstance(event, (ev.ApprovalRequested, ev.UserInputRequested)):
            self._emit(
                event, "approval_requested", session_id,
                request_id=str(
                    getattr(event, "request_id", "")
                    or getattr(getattr(event, "tool_call", None), "id", "")),
                tool_call_id=str(getattr(getattr(event, "tool_call", None), "id", "")),
                tool_name=str(getattr(getattr(event, "tool_call", None), "name", "")),
                reason=str(getattr(event, "reason", "") or getattr(event, "prompt", ""))[:300],
            )
            return
        if isinstance(event, (ev.ApprovalResolved, ev.UserInputResolved)):
            self._emit(
                event, "approval_resolved", session_id,
                request_id=str(getattr(event, "request_id", "") or ""),
                decision=str(getattr(event, "decision", "") or ""),
                answered=getattr(event, "answered", None),
                reason=str(getattr(event, "reason", "") or "")[:300],
            )
            return
        if isinstance(event, ev.SecurityDecisionRecorded):
            self._emit(
                event, "security_decision", session_id,
                tool_call_id=str(event.tool_call_id or ""),
                security=dict(event.security or {}),
            )
            return
        if isinstance(event, (
            ev.PermissionDenied, ev.HookTriggered,
            ev.MiddlewareEvaluated, ev.AcceptanceEvaluated,
        )):
            payload: dict[str, object] = {}
            for key in ("reason", "blocked", "action", "lifecycle_point"):
                if hasattr(event, key):
                    payload[key] = getattr(event, key)
            if hasattr(event, "security"):
                payload["security"] = dict(getattr(event, "security") or {})
            if hasattr(event, "acceptance"):
                payload["acceptance"] = dict(getattr(event, "acceptance") or {})
            self._emit(
                event, "guardrail", session_id,
                guardrail_type=type(event).__name__,
                **payload,
            )
            return
        if isinstance(event, ev.PlanUpdated):
            self._emit(
                event, "plan_updated", session_id,
                items=list(event.items),
                statuses=list(event.statuses),
                active_index=int(event.active_index),
                plan_control=dict(event.plan_control or {}),
                explanation=str(event.explanation or "")[:300],
            )
            return
        if isinstance(event, _context_events.ContextCompressed):
            self._emit(
                event, "compaction", session_id,
                before_tokens=int(event.before_tokens),
                after_tokens=int(event.after_tokens),
                strategy=str(event.strategy or ""),
                checkpoint_id=str(event.checkpoint_id or ""),
            )
            return
        if isinstance(event, _context_events.ContextMicrocompacted):
            self._emit(
                event, "compaction", session_id,
                strategy="microcompact",
                before_tokens=int(event.before_tokens),
                after_tokens=int(event.after_tokens),
            )
            return
        if isinstance(event, (
            _context_events.ContextCheckpointCreated,
            _context_events.CompactCheckpointCreated,
        )):
            self._emit(
                event, "context_checkpoint", session_id,
                checkpoint_id=str(getattr(event, "checkpoint_id", "") or ""),
                phase=str(getattr(event, "phase", "") or ""),
                history_hash=str(getattr(event, "history_hash", "") or ""),
                file_count=int(getattr(event, "file_count", 0) or 0),
            )
            return
        if isinstance(event, _context_events.KnowledgeLoaded):
            self._emit(
                event, "retrieval", session_id,
                document_ids=list(event.document_ids),
                chunk_ids=list(event.chunk_ids),
                sources=list(event.sources),
                tokens=int(event.tokens),
            )
            return
        if isinstance(event, (
            _context_events.MemoryLoaded, _context_events.MemoryWritten,
            _context_events.MemoryGovernanceChanged,
            _context_events.MemoryCandidateObserved,
        )):
            fields = {
                "memory_event": type(event).__name__,
                "action": str(getattr(event, "action", "") or ""),
                "scope": str(getattr(event, "scope", "") or ""),
                "status": str(getattr(event, "status", "") or ""),
                "source": str(getattr(event, "source", "") or ""),
                "memory_id": str(getattr(event, "memory_id", "") or ""),
                "candidate_id": str(getattr(event, "candidate_id", "") or ""),
                "result_count": getattr(event, "result_count", None),
            }
            self._emit(event, "memory", session_id, **fields)
            return
        if isinstance(event, _context_events.DecisionRecorded):
            self._emit(
                event, "decision", session_id,
                decision_id=str(event.decision_id or ""),
                decision_kind=str(event.kind or ""),
                candidates=list(event.candidates),
                chosen=str(event.chosen or ""),
                reason=str(event.reason or "")[:300],
                policy=str(event.policy or ""),
                evidence_digest=str(event.evidence_digest or ""),
                actor=str(event.actor or ""),
                metadata=dict(event.metadata or {}),
            )
            return
        if isinstance(event, ev.TaskStateChanged):
            self._emit(
                event, "task_state", session_id,
                task_id=str(event.task_id or ""),
                state=str(event.state or ""),
                previous_state=str(event.previous_state or ""),
                reason=str(event.reason or "")[:300],
            )
            return
        if isinstance(event, (ev.RunFinished, ev.RunFailed, ev.RunCancelled)):
            status = (
                "failed" if isinstance(event, ev.RunFailed)
                else "cancelled" if isinstance(event, ev.RunCancelled)
                else "succeeded")
            record_type = (
                "run_failed" if status == "failed"
                else "run_cancelled" if status == "cancelled"
                else "run_finished")
            self._emit(
                event, record_type, session_id, status=status,
                reason=str(getattr(event, "reason", "") or "")[:300])
            self._turn_id = ""
            self._step = 0
            return


def time_travel_path(workspace_root: Path, session_id: str) -> Path:
    return WorkspaceLayout.for_workspace(Path(workspace_root)).time_travel / (
        f"{_safe_tt_name(session_id)}.jsonl")


def _resolve_run_session(workspace_root: Path, run_id: str) -> str:
    if not run_id:
        return ""
    safe = _safe_tt_name(run_id)
    manifest = (
        WorkspaceLayout.for_workspace(Path(workspace_root)).observability_runs
        / safe / "manifest.json")
    try:
        raw = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    return str(raw.get("session_id") or "") if isinstance(raw, Mapping) else ""


def _find_session_file(workspace_root: Path, session_id: str) -> Optional[Path]:
    if not session_id:
        return None
    sessions = WorkspaceLayout.for_workspace(Path(workspace_root)).sessions
    if not sessions.is_dir():
        return None
    files = sorted(sessions.glob("*.jsonl"), reverse=True)
    for path in files:
        if path.stem == session_id:
            return path
    target = _safe_tt_name(session_id)
    for path in files:
        try:
            with path.open("r", encoding="utf-8") as handle:
                for index, line in enumerate(handle):
                    if index > 200:
                        break
                    if target not in line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    meta = record.get("_event_log")
                    meta = meta if isinstance(meta, Mapping) else {}
                    if target in {
                        str(record.get("session_id") or ""),
                        str(meta.get("session_id") or ""),
                    }:
                        return path
        except OSError:
            continue
    return None


def _read_jsonl_with_meta(path: Path) -> tuple[list[dict[str, object]], int]:
    records: list[dict[str, object]] = []
    skipped = 0
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                text = line.strip()
                if not text:
                    continue
                try:
                    raw = json.loads(text)
                except json.JSONDecodeError:
                    skipped += 1
                    continue
                if not isinstance(raw, Mapping):
                    skipped += 1
                    continue
                rec = dict(raw)
                meta = rec.get("_event_log")
                meta = meta if isinstance(meta, Mapping) else {}
                rec["_sequence"] = int(meta.get("sequence") or line_number)
                rec["_timestamp"] = float(
                    meta.get("timestamp") or rec.get("ts") or 0.0)
                rec["_digest"] = str(meta.get("digest") or "")
                rec["_previous_hash"] = str(meta.get("previous_hash") or "")
                records.append(rec)
    except OSError:
        return [], skipped
    return records, skipped


def _normalize_fallback_record(record: dict[str, object]) -> Optional[dict[str, object]]:
    rec = dict(record)
    raw_type = str(rec.get("type") or "")
    if raw_type in {"entry", "entry_inherit", "session_start", "session_meta",
                    "branch_summary", "loop_phase", "user_input", "tool_call",
                    "tool_result", "approval_requested", "approval_resolved",
                    "security_decision", "guardrail", "permission_denied",
                    "hook_triggered", "middleware_evaluated",
                    "acceptance_evaluated", "context_compressed",
                    "context_microcompacted", "context_checkpoint",
                    "knowledge_loaded", "memory_loaded", "memory_written",
                    "memory_governance_changed", "memory_candidate",
                    "plan_updated", "run_finished", "run_failed",
                    "run_cancelled", "history"}:
        pass
    else:
        return None
    if raw_type == "user_input":
        rec["type"] = "run_started"
        rec["user_input"] = str(rec.pop("content", "") or "")
    elif raw_type == "tool_call":
        rec.setdefault("tool_call_id", rec.get("id"))
        rec.setdefault("tool_name", rec.get("name"))
        rec.setdefault("arguments", rec.get("arguments") or {})
        rec.setdefault("arguments_digest", _tt_digest(rec.get("arguments") or {}))
    elif raw_type == "tool_result":
        rec.setdefault("tool_call_id", rec.get("id"))
        rec.setdefault("tool_name", rec.get("name") or "")
        rec.setdefault("content", str(rec.get("content") or ""))
        rec.setdefault("content_digest", _tt_digest(str(rec.get("content") or "")))
    elif raw_type == "security_decision":
        rec["type"] = "security_decision"
    elif raw_type in {"permission_denied", "hook_triggered", "middleware_evaluated",
                      "acceptance_evaluated"}:
        rec["type"] = "guardrail"
        rec["guardrail_type"] = raw_type
    elif raw_type == "context_compressed":
        rec["type"] = "compaction"
    elif raw_type == "context_microcompacted":
        rec["type"] = "compaction"
        rec.setdefault("strategy", "microcompact")
    elif raw_type == "knowledge_loaded":
        rec["type"] = "retrieval"
    elif raw_type.startswith("memory_"):
        rec["type"] = "memory"
        rec["memory_event"] = raw_type
    elif raw_type == "history":
        rec["type"] = "history_snapshot"
        messages = rec.get("messages")
        rec["history_reset"] = list(messages) if isinstance(messages, list) else []
    return rec


def load_time_travel_records(
    workspace_root: Path,
    *,
    session_id: str = "",
    run_id: str = "",
) -> tuple[list[dict[str, object]], dict[str, object]]:
    root = Path(workspace_root).expanduser().resolve()
    resolved_session = str(session_id or "") or _resolve_run_session(root, run_id)
    meta: dict[str, object] = {
        "session_id": resolved_session,
        "run_id": run_id,
        "source": "",
        "record_count": 0,
        "skipped": 0,
        "chain_checked": 0,
        "chain_ok": True,
    }
    tt_path = time_travel_path(root, resolved_session) if resolved_session else None
    if tt_path is not None and tt_path.is_file():
        records, skipped = _read_jsonl_with_meta(tt_path)
        meta.update({
            "source": "time_travel_recorder",
            "path": tt_path.name,
            "record_count": len(records),
            "skipped": skipped,
        })
    else:
        session_path = _find_session_file(root, resolved_session)
        if session_path is None:
            return [], meta
        raw_records, skipped = _read_jsonl_with_meta(session_path)
        records = []
        for raw in raw_records:
            normalized = _normalize_fallback_record(raw)
            if normalized is not None:
                records.append(normalized)
        meta.update({
            "source": "session_fallback",
            "path": session_path.name,
            "record_count": len(records),
            "skipped": skipped,
        })
    previous = ""
    checked = 0
    chain_ok = True
    for record in records:
        digest = str(record.get("_digest") or "")
        prev = str(record.get("_previous_hash") or "")
        if not digest:
            continue
        checked += 1
        if previous and prev and prev != previous:
            chain_ok = False
        previous = digest
    meta["chain_checked"] = checked
    meta["chain_ok"] = chain_ok
    return records, meta
