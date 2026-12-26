"""Agent-to-application acceptance evidence adapter."""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Iterable, Mapping, Optional

from krelcode.contracts.acceptance import AcceptanceEvidence, AcceptanceResult
from krelcode.contracts.agent import AgentContract, DeliverableKind
from krelcode.contracts.artifact import ArtifactProvenance, ArtifactStatus, ArtifactStorePort
from krelcode.contracts.runtime_task import ArtifactIdentity
from krelcode.contracts.storage_scope import StorageAccessScope
from krelcode.core.messages import Message
from krelcode.core.tool_schema import validate_tool_arguments

_TEST_COMMAND = re.compile(
    r"(?i)(?:^|[\s;&|])(?:"
    r"pytest|py\.test|tox|nox|unittest|"
    r"(?:python\d*|py)\s+-m\s+(?:pytest|unittest)|"
    r"(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test|"
    r"(?:cargo|go|dotnet)\s+test|"
    r"(?:mvn|gradle|gradlew|mvnw)\b.*\btest|"
    r"make\s+test|rspec|phpunit"
    r")\b",
)


def is_test_command(command: str) -> bool:
    """Return whether a shell command is an explicit test invocation."""

    return bool(_TEST_COMMAND.search(str(command or "")))


class AcceptanceGateError(RuntimeError):
    """The production task did not satisfy its frozen acceptance contract."""

    def __init__(self, result: AcceptanceResult) -> None:
        super().__init__(
            f"AgentContract 验收未通过: {result.status.value}"
            + (f" · {result.reason}" if result.reason else "")
        )
        self.result = result


class AcceptanceReviewRequired(AcceptanceGateError):
    """Acceptance is incomplete and requires an explicit human decision."""


def acceptance_evidence_from_history(
    history: Iterable[Message],
    *,
    workspace_version: Optional[Mapping[str, object]] = None,
) -> tuple[AcceptanceEvidence, ...]:
    messages = list(history)
    mutation_sequence = _latest_mutation_sequence(messages)
    version = dict(workspace_version or {})
    input_revision = _workspace_revision(version)
    evidence: list[AcceptanceEvidence] = []
    for sequence, message in enumerate(messages):
        if message.role != "tool":
            continue
        content = message.content or ""
        name = message.tool_name or "tool"
        meta = message.tool_meta or {}
        observed_at = float(meta.get("observed_at") or time.time())
        fresh = sequence > mutation_sequence
        freshness_reason = (
            "" if fresh
            else "工作区在该证据之后发生了变化，证据已过期"
        )
        evidence.append(AcceptanceEvidence(
            kind="tool-result",
            source=name,
            passed=not bool(message.tool_is_error),
            summary=f"{len(content)} chars",
            observed_at=observed_at,
            sequence=sequence,
            workspace_version=version,
            input_revision=input_revision,
            scope=(str(meta.get("path") or ""),),
            fresh=fresh,
            freshness_reason=freshness_reason,
            metadata={
                "tool_call_id": message.tool_call_id or "",
                "tool_name": name,
            },
        ))
        command = str(meta.get("command") or "")
        if (
            name in {"run_command", "job_output"}
            and not message.tool_is_error
            and is_test_command(command)
        ):
            evidence.append(AcceptanceEvidence(
                kind="test-result",
                source=name,
                passed=True,
                summary=content[:240],
                observed_at=observed_at,
                sequence=sequence,
                workspace_version=version,
                input_revision=input_revision,
                scope=(command[:500],),
                fresh=fresh,
                freshness_reason=freshness_reason,
                metadata={
                    "tool_call_id": message.tool_call_id or "",
                    "command": command[:500],
                },
            ))
        artifact_id = str((message.tool_meta or {}).get("artifact_id") or "")
        digest = str((message.tool_meta or {}).get("digest") or "")
        if artifact_id and digest:
            evidence.append(AcceptanceEvidence(
                kind="artifact",
                source=name,
                passed=not bool(message.tool_is_error),
                summary=f"artifact {artifact_id[:80]}",
                artifact=ArtifactIdentity(
                    kind="tool-output",
                    id=artifact_id,
                    version=digest[:16],
                    digest=digest,
                ),
                digest=digest,
                observed_at=observed_at,
                sequence=sequence,
                workspace_version=version,
                input_revision=input_revision,
                fresh=fresh,
                freshness_reason=freshness_reason,
                metadata={"tool_call_id": message.tool_call_id or ""},
            ))
    return tuple(evidence)


def _latest_mutation_sequence(messages: list[Message]) -> int:
    latest = -1
    for sequence, message in enumerate(messages):
        if message.role != "tool":
            continue
        meta = message.tool_meta or {}
        if str(meta.get("side_effect_kind") or "") in {
            "file_mutation",
            "external_state",
        }:
            latest = sequence
    return latest


def _workspace_revision(version: Mapping[str, object]) -> str:
    return str(
        version.get("tree_digest")
        or version.get("status_digest")
        or version.get("head")
        or ""
    )


def deliverable_evidence_from_contract(
    contract: AgentContract,
    workspace_root: Path,
    final_response: str,
    *,
    artifact_store: Optional[ArtifactStorePort] = None,
    workspace_version: Optional[Mapping[str, object]] = None,
    scope: StorageAccessScope | None = None,
) -> tuple[AcceptanceEvidence, ...]:
    """Resolve every declared deliverable against real workspace/artifact state."""
    evidence: list[AcceptanceEvidence] = []
    workspace = Path(workspace_root).resolve()
    response = str(final_response or "")
    version = dict(workspace_version or {})
    input_revision = _workspace_revision(version)
    for requirement in contract.deliverables.requirements:
        kind = DeliverableKind(requirement.kind)
        if kind is DeliverableKind.RESPONSE:
            evidence.append(AcceptanceEvidence(
                kind="deliverable",
                source="agent.contract",
                passed=bool(response.strip()),
                summary=f"{len(response)} chars",
                deliverable_id=requirement.id,
                digest=hashlib.sha256(
                    response.encode("utf-8")).hexdigest(),
                workspace_version=version,
                input_revision=input_revision,
                fresh=True,
            ))
            continue
        if requirement.artifact_id:
            if artifact_store is None:
                evidence.append(_failed_deliverable(
                    requirement.id, "artifact store 未配置"))
                continue
            try:
                ref = artifact_store.stat(
                    requirement.artifact_id, scope=scope)
            except Exception as exc:
                evidence.append(_failed_deliverable(
                    requirement.id,
                    f"Artifact 不可用: {type(exc).__name__}"))
                continue
            evidence.append(AcceptanceEvidence(
                kind="deliverable",
                source="agent.contract",
                passed=True,
                summary=f"artifact {ref.artifact_id}",
                artifact=ArtifactIdentity(
                    kind="deliverable",
                    id=ref.artifact_id,
                    version=ref.digest[:16],
                    digest=ref.digest,
                    metadata={"deliverable_id": requirement.id},
                ),
                deliverable_id=requirement.id,
                digest=ref.digest,
                workspace_version=version,
                input_revision=input_revision,
                fresh=True,
                metadata={"artifact_id": ref.artifact_id},
            ))
            continue
        if kind is DeliverableKind.JSON and not requirement.path:
            data = response.encode("utf-8")
            passed, summary = _json_deliverable_status(
                data, requirement.schema)
            artifact = None
            if requirement.artifact_required:
                if artifact_store is None:
                    passed = False
                    summary = "artifact store 未配置"
                else:
                    ref = artifact_store.put(
                        data,
                        media_type=requirement.media_type or "application/json",
                        name=f"{requirement.id}.json",
                        status=ArtifactStatus.READY,
                        tenant_id=scope.tenant_id if scope is not None else "",
                        principal_id=(
                            scope.principal_id if scope is not None else ""),
                        project_id=(
                            scope.project_id if scope is not None else ""),
                        task_id=scope.task_id if scope is not None else "",
                        session_id=scope.session_id if scope is not None else "",
                        provenance=ArtifactProvenance(
                            agent_id=(
                                scope.agent_id if scope is not None else ""),
                        ),
                        metadata={
                            "deliverable_id": requirement.id,
                            "contract_id": contract.contract_id,
                            "workspace_id": (
                                scope.workspace_id
                                if scope is not None else ""),
                            "execution_id": (
                                scope.execution_id
                                if scope is not None else ""),
                        },
                    )
                    artifact = ArtifactIdentity(
                        kind="deliverable",
                        id=ref.artifact_id,
                        version=ref.digest[:16],
                        digest=ref.digest,
                        metadata={"deliverable_id": requirement.id},
                    )
            evidence.append(AcceptanceEvidence(
                kind="deliverable",
                source="agent.contract",
                passed=passed,
                summary=summary,
                artifact=artifact,
                deliverable_id=requirement.id,
                digest=hashlib.sha256(data).hexdigest(),
                workspace_version=version,
                input_revision=input_revision,
                fresh=True,
                metadata={"kind": kind.value, "source": "final_response"},
            ))
            continue
        path, path_error = _safe_deliverable_path(
            workspace, requirement.path)
        if path_error:
            evidence.append(_failed_deliverable(requirement.id, path_error))
            continue
        if path is None:
            evidence.append(_failed_deliverable(
                requirement.id, "交付物缺少路径"))
            continue
        if not path.exists():
            evidence.append(_failed_deliverable(
                requirement.id, f"交付物不存在: {requirement.path}"))
            continue
        if kind is DeliverableKind.DIRECTORY or path.is_dir():
            if not path.is_dir():
                evidence.append(_failed_deliverable(
                    requirement.id, "交付物不是目录"))
                continue
            if requirement.artifact_required:
                evidence.append(_failed_deliverable(
                    requirement.id,
                    "目录交付物需要声明可寻址的归档文件",
                ))
                continue
            evidence.append(AcceptanceEvidence(
                kind="deliverable",
                source="agent.contract",
                passed=True,
                summary=f"directory {requirement.path}",
                deliverable_id=requirement.id,
                workspace_version=version,
                input_revision=input_revision,
                scope=(requirement.path,),
                fresh=True,
            ))
            continue
        if not path.is_file():
            evidence.append(_failed_deliverable(
                requirement.id, "交付物不是普通文件"))
            continue
        data = path.read_bytes()
        if (
            requirement.max_bytes is not None
            and len(data) > requirement.max_bytes
        ):
            evidence.append(_failed_deliverable(
                requirement.id,
                f"交付物超过大小上限: {len(data)} > {requirement.max_bytes}",
            ))
            continue
        digest = hashlib.sha256(data).hexdigest()
        passed = True
        summary = f"{len(data)} bytes"
        if kind is DeliverableKind.JSON:
            passed, summary = _json_deliverable_status(
                data, requirement.schema)
        artifact = None
        if requirement.artifact_required:
            if artifact_store is None:
                passed = False
                summary = "artifact store 未配置"
            else:
                ref = artifact_store.put(
                    data,
                    media_type=(
                        requirement.media_type
                        or "application/octet-stream"),
                    name=requirement.path,
                    status=ArtifactStatus.READY,
                    tenant_id=scope.tenant_id if scope is not None else "",
                    principal_id=(
                        scope.principal_id if scope is not None else ""),
                    project_id=(
                        scope.project_id if scope is not None else ""),
                    task_id=scope.task_id if scope is not None else "",
                    session_id=scope.session_id if scope is not None else "",
                    provenance=ArtifactProvenance(
                        agent_id=scope.agent_id if scope is not None else "",
                    ),
                    metadata={
                        "deliverable_id": requirement.id,
                        "contract_id": contract.contract_id,
                        "workspace_id": (
                            scope.workspace_id
                            if scope is not None else ""),
                        "execution_id": (
                            scope.execution_id if scope is not None else ""),
                    },
                )
                artifact = ArtifactIdentity(
                    kind="deliverable",
                    id=ref.artifact_id,
                    version=ref.digest[:16],
                    digest=ref.digest,
                    metadata={
                        "deliverable_id": requirement.id,
                        "media_type": ref.media_type,
                    },
                )
        evidence.append(AcceptanceEvidence(
            kind="deliverable",
            source="agent.contract",
            passed=passed,
            summary=summary,
            artifact=artifact,
            deliverable_id=requirement.id,
            digest=digest,
            workspace_version=version,
            input_revision=input_revision,
            scope=(requirement.path,),
            fresh=True,
            metadata={
                "path": requirement.path,
                "kind": kind.value,
            },
        ))
    return tuple(evidence)


def _safe_deliverable_path(
    workspace: Path,
    raw: str,
) -> tuple[Optional[Path], str]:
    text = str(raw or "").strip()
    if not text:
        return None, ""
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = workspace / candidate
    try:
        resolved = candidate.resolve()
        resolved.relative_to(workspace)
    except (OSError, ValueError):
        return None, f"交付物路径越界: {text}"
    return resolved, ""


def _json_deliverable_status(
    data: bytes,
    schema: object,
) -> tuple[bool, str]:
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return False, f"JSON 交付物无法解析: {type(exc).__name__}"
    if isinstance(schema, dict) and schema:
        errors = validate_tool_arguments(schema, value)
        if errors:
            return False, "JSON Schema 校验失败: " + "; ".join(
                error.render() for error in errors[:10])
    return True, "JSON Schema 校验通过"


def _failed_deliverable(
    deliverable_id: str,
    reason: str,
) -> AcceptanceEvidence:
    return AcceptanceEvidence(
        kind="deliverable",
        source="agent.contract",
        passed=False,
        summary=reason,
        deliverable_id=deliverable_id,
    )


__all__ = [
    "acceptance_evidence_from_history",
    "AcceptanceGateError",
    "AcceptanceReviewRequired",
    "deliverable_evidence_from_contract",
]
