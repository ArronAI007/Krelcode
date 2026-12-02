"""Append-only compliance audit log.

This is intentionally separate from the resumable session recorder.  Session
JSONL is optimized for replay and may be deleted/archived with a session;
enterprise audit evidence is append-only, sequence-numbered and hash-chained.

The writer records content-light, redacted event summaries.  It never copies
credentials, access tokens or full tool output into the audit channel, and the
``required`` mode is fail-closed: if an audit append cannot be persisted the
originating agent run fails instead of executing without evidence.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, Mapping, Optional

from ..core.events import (
    AgentEvent,
    ActionInterrupted,
    ApprovalResolved,
    ApprovalRequested,
    ArtifactLifecycleChanged,
    DirectiveApplied,
    ErrorClassified,
    ErrorOccurred,
    EnvironmentLifecycleChanged,
    InterruptAcknowledged,
    InterruptRequested,
    MemoryGovernanceChanged,
    PermissionDenied,
    RunCancelled,
    RunFinished,
    RunStarted,
    SideEffectConfirmationRequired,
    SecurityDecisionRecorded,
    ToolCallCompleted,
    ToolCallStarted,
)
from ..core.events import EventBus
from ..core.redact import SecretRedactor
from ..contracts.storage_scope import StorageAccessScope, StorageScopeError
from ..contracts.content_capture import (
    ContentCapturePolicy,
    capture_policy_from_section,
)
from .audit_events import (
    DEFAULT_MAX_VALUE_CHARS,
    capture_record_data as _capture_record_data,
    capture_text as _capture_text,
    capture_value as _capture_value,
    event_correlation as _event_correlation,
    redact_value as _redact_value,
    safe_text as _safe_text,
)
from .audit_extended_events import extended_audit_record

if TYPE_CHECKING:
    from .runtime_evidence import RuntimeSideEffectEvidenceAdapter


AUDIT_SCHEMA = 1
AUDIT_MODES = ("off", "hash-chain", "hmac")
class AuditError(RuntimeError):
    """Audit initialization/append/verification failure."""
def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on", "enabled"}:
        return True
    if normalized in {"0", "false", "no", "off", "disabled"}:
        return False
    raise AuditError(f"审计布尔值无效: {value!r}")


def canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False,
    )


def _digest(prev_hash: str, payload: Mapping[str, Any]) -> str:
    material = prev_hash.encode("ascii") + canonical_json(payload).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _hmac_digest(prev_hash: str, payload: Mapping[str, Any], key: bytes) -> str:
    material = prev_hash.encode("ascii") + canonical_json(payload).encode("utf-8")
    return hmac.new(key, material, hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class AuditConfig:
    enabled: bool = False
    required: bool = False
    path: Path = Path(".krelcode/audit/audit.jsonl")
    mode: str = "hash-chain"
    hmac_key_env: str = ""
    max_record_bytes: int = 64_000
    capture_policy: ContentCapturePolicy = field(
        default_factory=lambda: ContentCapturePolicy.profile_defaults(
            "local-debug"))

    @classmethod
    def from_mapping(
        cls,
        value: Optional[Mapping[str, Any]],
        *,
        workspace: Optional[Path] = None,
    ) -> "AuditConfig":
        raw = value or {}
        if not isinstance(raw, Mapping):
            raise AuditError("enterprise.audit 必须是 TOML table")
        enabled = _as_bool(raw.get("enabled"), False)
        required = _as_bool(raw.get("required"), False)
        mode = str(raw.get("mode", "hash-chain") or "hash-chain").lower()
        if mode not in AUDIT_MODES:
            raise AuditError("enterprise.audit.mode 必须是 off/hash-chain/hmac")
        if required and not enabled:
            raise AuditError("enterprise.audit.required=true 时必须启用 audit.enabled")
        if required and mode == "off":
            raise AuditError("enterprise.audit.required=true 时 mode 不能为 off")
        path_raw = str(raw.get("path", ".krelcode/audit/audit.jsonl") or
                       ".krelcode/audit/audit.jsonl")
        path = Path(path_raw).expanduser()
        if not path.is_absolute():
            path = Path(workspace or Path.cwd()).expanduser().resolve() / path
        try:
            max_bytes = max(1_024, int(raw.get("max_record_bytes", 64_000)))
        except (TypeError, ValueError) as exc:
            raise AuditError("enterprise.audit.max_record_bytes 必须是整数") from exc
        capture_policy = capture_policy_from_section(
            raw,
            default_profile="local-debug",
        )
        return cls(
            enabled=enabled,
            required=required,
            path=path,
            mode=mode,
            hmac_key_env=str(raw.get("hmac_key_env", "") or "").strip(),
            max_record_bytes=max_bytes,
            capture_policy=capture_policy,
        )

    @property
    def enabled_and_not_off(self) -> bool:
        return self.enabled and self.mode != "off"


@dataclass(frozen=True)
class AuditVerification:
    valid: bool
    records: int
    path: Path
    first_error: str = ""
    last_hash: str = ""
    last_sequence: int = 0

    def as_record(self) -> Dict[str, Any]:
        return {
            "valid": self.valid,
            "records": self.records,
            "path": str(self.path),
            "first_error": self.first_error,
            "last_hash": self.last_hash,
            "last_sequence": self.last_sequence,
        }


def _last_chain_state(path: Path) -> tuple[int, str]:
    if not path.is_file():
        return 0, "0" * 64
    last_valid: Optional[Dict[str, Any]] = None
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                parsed = json.loads(line)
                if isinstance(parsed, dict) and parsed.get("hash"):
                    last_valid = parsed
    except (OSError, json.JSONDecodeError) as exc:
        raise AuditError(f"审计文件初始化失败: {path}: {exc}") from exc
    if last_valid is None:
        return 0, "0" * 64
    try:
        sequence = int(last_valid.get("seq", 0))
        digest = str(last_valid["hash"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AuditError(f"审计文件最后记录无效: {path}") from exc
    return max(0, sequence), digest


class ComplianceAuditor:
    """An EventBus subscriber that writes an append-only audit chain."""

    def __init__(
        self,
        path: Path,
        *,
        organization: str = "",
        tenant_id: str = "",
        principal: str = "",
        session_id: str = "",
        policy_version: str = "",
        config: Optional[AuditConfig] = None,
        redactor: Optional[SecretRedactor] = None,
        hmac_key: Optional[bytes] = None,
        required: bool = False,
        enabled: bool = True,
        max_record_bytes: int = 64_000,
        capture_policy: ContentCapturePolicy | None = None,
    ) -> None:
        self.path = Path(path)
        self.organization = str(organization)
        self.tenant_id = str(tenant_id or organization)
        self.principal = str(principal)
        self.session_id = str(session_id)
        self.policy_version = str(policy_version)
        self.config = config or AuditConfig(
            enabled=enabled, required=required, path=self.path,
            mode="hash-chain", max_record_bytes=max_record_bytes)
        self.redactor = redactor or SecretRedactor()
        self.hmac_key = hmac_key
        self.required = bool(required or self.config.required)
        self.enabled = bool(
            enabled and self.config.enabled and self.config.mode != "off")
        self.max_record_bytes = max(1_024, int(max_record_bytes or 64_000))
        self.capture_policy = (
            capture_policy
            or self.config.capture_policy
        )
        self._unsub: Optional[Callable[[], None]] = None
        self._lock = threading.Lock()
        self._sequence = 0
        self._prev_hash = "0" * 64
        self._initialized = False

    @classmethod
    def from_config(
        cls,
        value: Optional[Mapping[str, Any]],
        *,
        workspace: Path,
        organization: str = "",
        tenant_id: str = "",
        principal: str = "",
        session_id: str = "",
        policy_version: str = "",
        redactor: Optional[SecretRedactor] = None,
        environ: Optional[Mapping[str, str]] = None,
    ) -> "ComplianceAuditor":
        config = AuditConfig.from_mapping(value, workspace=workspace)
        env = os.environ if environ is None else environ
        key = None
        if config.mode == "hmac":
            env_name = config.hmac_key_env
            raw_key = str(env.get(env_name, "") or "")
            if not raw_key:
                raise AuditError(
                    f"启用 HMAC 审计但环境变量 {env_name} 未设置")
            key = raw_key.encode("utf-8")
            if redactor is not None:
                redactor.add(raw_key)
        return cls(
            config.path,
            organization=organization,
            tenant_id=tenant_id or organization,
            principal=principal,
            session_id=session_id,
            policy_version=policy_version,
            config=config,
            redactor=redactor,
            hmac_key=key,
            required=config.required,
            enabled=config.enabled and config.mode != "off",
            capture_policy=config.capture_policy,
        )

    def initialize(self) -> None:
        if self._initialized:
            return
        if not self.enabled:
            self._initialized = True
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                os.chmod(self.path.parent, 0o700)
            except OSError:
                pass
            if self.path.is_file() and self.path.stat().st_size:
                verification = verify_audit_file(
                    self.path, hmac_key=self.hmac_key)
                if not verification.valid:
                    raise AuditError(
                        f"审计日志完整性校验失败: {verification.first_error}")
                self._sequence = verification.last_sequence
                self._prev_hash = verification.last_hash or ("0" * 64)
                with self.path.open("rb") as handle:
                    handle.seek(-1, os.SEEK_END)
                    if handle.read(1) != b"\n":
                        with self.path.open("ab") as append:
                            append.write(b"\n")
            else:
                self._sequence, self._prev_hash = 0, "0" * 64
            self._initialized = True
        except Exception as exc:
            if self.required:
                raise AuditError(f"审计日志无法初始化: {self.path}: {exc}") from exc
            self.enabled = False

    def attach(self, bus: EventBus) -> None:
        self.initialize()
        self._unsub = bus.subscribe(self.on_event)
        if self.enabled:
            self.record("audit_started", {
                "organization": self.organization,
                "policy_version": self.policy_version,
                "session_id": self.session_id,
            })

    def detach(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    async def on_event(self, event: AgentEvent) -> None:
        event_session = str(getattr(event, "session_id", "") or "")
        if event_session:
            self.session_id = event_session
        record = _event_audit_record(
            event,
            self.redactor,
            self.capture_policy,
        ) or extended_audit_record(
            event,
            self.redactor,
            self.capture_policy,
        )
        if record is None:
            return
        self.record(
            record[0],
            record[1],
            correlation=_event_correlation(event),
            source_timestamp=float(
                getattr(event, "source_timestamp", 0.0) or 0.0),
            observed_at=float(
                getattr(event, "observed_at", 0.0) or 0.0),
        )

    def _payload(
        self,
        event_type: str,
        data: Mapping[str, Any],
        *,
        timestamp: Optional[float] = None,
        correlation: Optional[Mapping[str, str]] = None,
        source_timestamp: float = 0.0,
        observed_at: float = 0.0,
    ) -> Dict[str, Any]:
        observed = time.time() if timestamp is None else float(timestamp)
        source = float(source_timestamp or observed)
        payload = {
            "schema": AUDIT_SCHEMA,
            "seq": self._sequence + 1,
            "event_id": uuid.uuid4().hex,
            "ts": observed,
            "source_timestamp": source,
            "observed_at": float(observed_at or observed),
            "org": self.organization,
            "tenant_id": self.tenant_id,
            "policy_version": self.policy_version,
            "principal": self.principal,
            "session_id": self.session_id,
            "type": str(event_type),
            "data": _redact_value(data, self.redactor),
        }
        for key, value in (correlation or {}).items():
            if value:
                payload[key] = str(value)
        return payload

    def record(
        self,
        event_type: str,
        data: Optional[Mapping[str, Any]] = None,
        *,
        timestamp: Optional[float] = None,
        correlation: Optional[Mapping[str, str]] = None,
        source_timestamp: float = 0.0,
        observed_at: float = 0.0,
    ) -> Optional[Dict[str, Any]]:
        """Append one record; return the written record when enabled."""
        if not self.enabled:
            return None
        with self._lock:
            if not self._initialized:
                self.initialize()
            selected_data = _capture_record_data(
                event_type,
                data or {},
                self.capture_policy,
            )
            payload = self._payload(
                event_type,
                selected_data,
                timestamp=timestamp,
                correlation=correlation,
                source_timestamp=source_timestamp,
                observed_at=observed_at,
            )
            prev_hash = self._prev_hash
            payload["prev_hash"] = prev_hash
            if self.config.mode == "hmac":
                if self.hmac_key is None:
                    if self.required:
                        raise AuditError("HMAC 审计缺少密钥")
                    self.enabled = False
                    return None
                base_payload = {
                    key: value for key, value in payload.items()
                    if key not in {"hash", "hmac"}
                }
                payload["hmac"] = _hmac_digest(
                    prev_hash, base_payload, self.hmac_key)
                # Keep a normal hash chain too; it lets offline clients verify
                # ordering even when they intentionally omit the HMAC key.
                payload["hash"] = _digest(prev_hash, base_payload)
            else:
                payload["hash"] = _digest(prev_hash, {
                    key: value for key, value in payload.items()
                    if key != "hash"
                })
            line = canonical_json(payload)
            if len(line.encode("utf-8")) > self.max_record_bytes:
                if self.required:
                    raise AuditError("审计记录超过 max_record_bytes")
                return None
            try:
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
            except OSError as exc:
                if self.required:
                    raise AuditError(f"审计记录写入失败: {self.path}: {exc}") from exc
                self.enabled = False
                return None
            self._sequence = int(payload["seq"])
            self._prev_hash = str(payload["hash"])
            return payload

    def export(self, destination: Path) -> Path:
        """Copy the audit chain to an explicitly requested export path."""
        destination = Path(destination).expanduser()
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            data = self.path.read_bytes() if self.path.is_file() else b""
            destination.write_bytes(data)
            os.chmod(destination, 0o600)
        except OSError as exc:
            raise AuditError(f"审计导出失败: {destination}: {exc}") from exc
        return destination

    def runtime_evidence_adapter(self, *, high_assurance: bool = False, raw_path: Optional[Path] = None) -> "RuntimeSideEffectEvidenceAdapter":
        """Build an opt-in OS evidence sink only for fail-closed enterprise use."""
        from .runtime_evidence import RuntimeSideEffectEvidenceAdapter

        return RuntimeSideEffectEvidenceAdapter(
            self,
            high_assurance=high_assurance,
            raw_path=raw_path,
        )

    def query(
        self,
        *,
        scope: StorageAccessScope | None = None,
        limit: int = 1_000,
    ) -> tuple[Dict[str, Any], ...]:
        """Return only audit records visible in the caller's scope."""
        if scope is None:
            if self.required:
                raise StorageScopeError(
                    "必须为企业审计查询提供 StorageAccessScope")
        else:
            scope.validate()
        verification = verify_audit_file(self.path, hmac_key=self.hmac_key)
        if not verification.valid:
            raise AuditError(
                f"审计日志完整性校验失败: {verification.first_error}")
        records: list[Dict[str, Any]] = []
        with self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                raw = json.loads(line)
                if not isinstance(raw, dict):
                    continue
                if scope is not None and not scope.allows({
                    "tenant_id": raw.get("tenant_id") or raw.get("org", ""),
                    "principal_id": raw.get("principal", ""),
                    "session_id": raw.get("session_id", ""),
                }):
                    continue
                records.append(raw)
        return tuple(records[-max(1, int(limit)):])


def _event_audit_record(
    event: AgentEvent,
    redactor: SecretRedactor,
    capture: ContentCapturePolicy,
) -> Optional[tuple[str, Dict[str, Any]]]:
    """Map typed agent events to content-light audit summaries."""
    if isinstance(event, RunStarted):
        return "user_input", {
            "turn_id": event.turn_id,
            "session_id": event.session_id,
            "task_id": event.task_id,
            "business_task_id": event.business_task_id,
            "runtime_execution_id": event.runtime_execution_id,
            "parent_task_id": event.parent_task_id,
            "application": _redact_value(
                dict(event.application), redactor),
            "agent_contract": _redact_value(
                dict(event.agent_contract), redactor),
            "workflow": _redact_value(dict(event.workflow), redactor),
            "content": _capture_text(
                event.user_input, redactor, capture, "prompt"),
        }
    if isinstance(event, ToolCallStarted):
        return "tool_call", {
            "tool_call_id": event.tool_call.id,
            "tool": event.tool_call.name,
            "arguments": _capture_value(
                event.tool_call.arguments,
                redactor,
                capture,
                "tool_arguments",
            ),
        }
    if isinstance(event, ToolCallCompleted):
        return "tool_result", {
            "tool_call_id": event.tool_call.id,
            "tool": event.tool_call.name,
            "is_error": bool(event.is_error),
            "content": _capture_text(
                event.content, redactor, capture, "tool_results"),
            "execution": _redact_value(
                dict(event.execution), redactor),
        }
    if isinstance(event, SecurityDecisionRecorded):
        return "security_decision", {
            "tool_call_id": event.tool_call_id,
            "security": _redact_value(dict(event.security), redactor),
        }
    if isinstance(event, ApprovalRequested):
        return "approval_requested", {
            "tool_call_id": event.tool_call.id,
            "tool": event.tool_call.name,
            "reason": _safe_text(event.reason, redactor=redactor),
            "approval_request": _redact_value(
                dict(event.approval_request), redactor),
        }
    if isinstance(event, ApprovalResolved):
        return "approval_resolved", {
            "request_id": event.request_id,
            "decision": event.decision,
            "tool_call_id": event.tool_call_id,
            "tool_name": event.tool_name,
            "scope": event.scope,
            "approver": event.approver,
            "reason": _safe_text(event.reason, redactor=redactor),
            "grant_id": event.grant_id,
            "revalidation": event.revalidation,
        }
    if isinstance(event, PermissionDenied):
        return "permission_denied", {
            "tool_call_id": event.tool_call.id,
            "tool": event.tool_call.name,
            "reason": _safe_text(event.reason, redactor=redactor),
        }
    if isinstance(event, InterruptRequested):
        return "interrupt_requested", {
            "request_id": event.request_id,
            "scope": event.scope,
            "task_id": event.task_id,
            "action_id": event.action_id,
            "reason": _safe_text(event.reason, redactor=redactor),
            "operator": event.operator,
            "force": bool(event.force),
        }
    if isinstance(event, InterruptAcknowledged):
        return "interrupt_acknowledged", {
            "request_id": event.request_id,
            "scope": event.scope,
            "task_id": event.task_id,
            "action_id": event.action_id,
            "task_preserved": bool(event.task_preserved),
        }
    if isinstance(event, ActionInterrupted):
        return "action_interrupted", {
            "action_id": event.action_id,
            "tool_call_id": event.tool_call_id,
            "reason": _safe_text(event.reason, redactor=redactor),
            "request_id": event.request_id,
            "task_preserved": bool(event.task_preserved),
        }
    if isinstance(event, DirectiveApplied):
        return "directive_applied", {
            "directive_id": event.directive_id,
            "kind": event.kind,
            "status": event.status,
            "plan_revision_id": event.plan_revision_id,
            "requires_reapproval": bool(event.requires_reapproval),
            "evidence": _redact_value(dict(event.evidence), redactor),
        }
    if isinstance(event, MemoryGovernanceChanged):
        return "memory_governance_changed", {
            "memory_id": event.memory_id,
            "action": event.action,
            "scope": event.scope,
            "kind": event.kind,
            "previous_revision": event.previous_revision,
            "revision": event.revision,
            "tombstone_ids": list(event.tombstone_ids),
            "affected_ids": list(event.affected_ids),
            "reason": _safe_text(event.reason, redactor=redactor),
            "policy_version": event.policy_version,
            "operator": event.operator,
            "index_latency_ms": event.index_latency_ms,
        }
    if isinstance(event, SideEffectConfirmationRequired):
        return "side_effect_confirmation_required", {
            "effect_id": event.effect_id,
            "task_id": event.task_id,
            "action_id": event.action_id,
            "tool_call_id": event.tool_call_id,
            "kind": event.kind,
            "resource": _safe_text(event.resource, redactor=redactor),
            "status": event.status,
            "reason": _safe_text(event.reason, redactor=redactor),
        }
    if isinstance(event, ArtifactLifecycleChanged):
        return "artifact_changed", {
            "artifact_id": event.artifact_id,
            "status": event.status,
            "kind": event.kind,
            "uri": _capture_text(event.uri, redactor, capture, "paths"),
            "media_type": event.media_type,
            "version": event.version,
            "digest": event.digest,
            "size": event.size,
            "action_id": event.action_id,
        }
    if isinstance(event, EnvironmentLifecycleChanged):
        return "environment_lifecycle", {
            "environment_id": event.environment_id,
            "action": event.action,
            "state": event.state,
            "task_id": event.task_id,
            "session_id": event.session_id,
            "contract_digest": event.contract_digest,
            "backend": event.backend,
            "detail": _redact_value(dict(event.detail), redactor),
        }
    if isinstance(event, ErrorClassified):
        return "error_classified", {
            "category": event.category,
            "code": event.code,
            "message": _safe_text(event.message, redactor=redactor),
            "source": event.source,
            "retryable": event.retryable,
            "requires_user": event.requires_user,
            "recovery_options": list(event.recovery_options),
        }
    if isinstance(event, RunFinished):
        return "run_finished", {
            "turn_id": event.turn_id,
            "final_text": _capture_text(
                event.final_text, redactor, capture, "model_output"),
        }
    if isinstance(event, RunCancelled):
        return "run_cancelled", {
            "turn_id": event.turn_id,
            "reason": _safe_text(event.reason, redactor=redactor),
        }
    if isinstance(event, ErrorOccurred):
        return "error", {
            "error": _safe_text(event.error, redactor=redactor),
            "context": _safe_text(event.context, redactor=redactor),
        }
    return None


def _verify_record(
    record: Mapping[str, Any],
    *,
    previous_hash: str,
    previous_seq: int,
    hmac_key: Optional[bytes],
) -> tuple[bool, str, str, int]:
    if not isinstance(record, Mapping):
        return False, "记录不是 JSON object", previous_hash, previous_seq
    if record.get("schema") != AUDIT_SCHEMA:
        return False, "审计 schema 不兼容", previous_hash, previous_seq
    if not str(record.get("event_id", "") or "").strip():
        return False, "缺少 event_id", previous_hash, previous_seq
    if not str(record.get("type", "") or "").strip():
        return False, "缺少 event type", previous_hash, previous_seq
    seq_raw = record.get("seq")
    if not isinstance(seq_raw, (int, str)):
        return False, "缺少合法 seq", previous_hash, previous_seq
    try:
        seq = int(seq_raw)
    except (TypeError, ValueError):
        return False, "缺少合法 seq", previous_hash, previous_seq
    if seq != previous_seq + 1:
        return False, f"seq 不连续: 期望 {previous_seq + 1}, 实际 {seq}", previous_hash, previous_seq
    if str(record.get("prev_hash", "")) != previous_hash:
        return False, f"第 {seq} 条 prev_hash 断链", previous_hash, previous_seq
    payload = {key: value for key, value in record.items() if key != "hash"}
    expected = _digest(previous_hash, {
        key: value for key, value in payload.items() if key != "hmac"
    })
    if not hmac.compare_digest(str(record.get("hash", "")), expected):
        return False, f"第 {seq} 条 hash 无效", previous_hash, previous_seq
    if "hmac" in record:
        if hmac_key is None:
            return False, f"第 {seq} 条需要 HMAC 密钥", previous_hash, previous_seq
        expected_hmac = _hmac_digest(previous_hash, {
            key: value for key, value in payload.items() if key != "hmac"
        }, hmac_key)
        if not hmac.compare_digest(str(record["hmac"]), expected_hmac):
            return False, f"第 {seq} 条 HMAC 无效", previous_hash, previous_seq
    return True, "", str(record["hash"]), seq


AuditLog = ComplianceAuditor


def verify_audit_file(
    path: Path,
    *,
    hmac_key: Optional[bytes] = None,
) -> AuditVerification:
    """Verify sequence, hash links and optional HMAC for a JSONL audit log."""
    path = Path(path).expanduser()
    if not path.is_file():
        return AuditVerification(False, 0, path, "审计文件不存在")
    previous_hash = "0" * 64
    previous_seq = 0
    count = 0
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as exc:
                    return AuditVerification(
                        False, count, path, f"第 {line_number} 行 JSON 无效: {exc}",
                        previous_hash, previous_seq)
                ok, error, previous_hash, previous_seq = _verify_record(
                    record,
                    previous_hash=previous_hash,
                    previous_seq=previous_seq,
                    hmac_key=hmac_key,
                )
                if not ok:
                    return AuditVerification(
                        False, count, path, error, previous_hash, previous_seq)
                count += 1
    except OSError as exc:
        return AuditVerification(False, count, path, str(exc), previous_hash, previous_seq)
    return AuditVerification(True, count, path, "", previous_hash, previous_seq)
