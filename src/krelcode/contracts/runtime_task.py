"""Provider-neutral task definition submitted to a production runtime.

Split out of ``contracts.runtime`` alongside ``runtime_state``. The dependency is
one-way (task → state): the state machine never imports submission concerns."""

from __future__ import annotations

import hashlib, json
from ..core.messages import ImageRef
from ..core.paths import as_path
from .application import ApplicationRequest, TaskBudget
from .architecture import ExecutionTopology, RuntimeResponsibilityManifest
from .attribution import AttributionStatus, UsageAttribution, stable_project_id
from .environment import EnvironmentInstance
from .identity import HarnessReleaseIdentity, RuntimeIdentity, RuntimeSandboxBinding
from .isolation import TaskCapabilityGrant
from .task_lifecycle import TaskCancelMode, TaskContinuation
from .task_phase import TaskPhaseDescriptor
from dataclasses import dataclass, field as dataclass_field, replace
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Sequence

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .agent import AgentContract

from .runtime_state import (
    RuntimeCheckpointRef,
    RuntimeLease,
    RuntimeTaskState,
    RuntimeTaskStatus,
)

__all__ = [
    "AcceptanceContractReference",
    "ArtifactIdentity",
    "DurabilityProfile",
    "PermissionMode",
    "RunMode",
    "RuntimeRetryPolicy",
    "RuntimeTask",
    "TaskPriority",
    "TaskSelectionConstraints",
    "TaskSubmission",
    "_runtime_mapping",
    "_runtime_string_tuple",
    "acceptance_contract_digest",
]


class RunMode(str, Enum):
    """当前进程发起查询的运行形态；工具池和权限据此做差异化暴露。"""

    REPL = "repl"
    PRINT = "print"
    JSON = "json"
    SDK = "sdk"
    REVIEW = "review"
    SUBAGENT = "subagent"

class PermissionMode(str, Enum):
    DEFAULT = "default"
    READ_ONLY = "read-only"
    AUTO_APPROVE = "auto-approve"
    PLAN = "plan"

class TaskPriority(str, Enum):
    """Business-facing priority tier independent from Runtime status."""

    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"

    @property
    def score(self) -> int:
        return {
            TaskPriority.LOW: 0,
            TaskPriority.NORMAL: 1,
            TaskPriority.HIGH: 2,
            TaskPriority.URGENT: 3,
        }[self]

@dataclass(frozen=True)
class TaskSelectionConstraints:
    """Declarative Agent/Runtime conditions attached to an async submission."""

    route_key: str = ""
    agent_definition: str = ""
    capability_tags: tuple[str, ...] = ()
    version_range: str = ""
    environment_requirements: tuple[str, ...] = ()
    workspace_id: str = ""
    runtime_release_id: str = ""
    runtime_release_hash: str = ""
    metadata: Mapping[str, object] = dataclass_field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "route_key", "agent_definition", "version_range",
            "workspace_id", "runtime_release_id", "runtime_release_hash",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        for name in ("capability_tags", "environment_requirements"):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip().casefold()
                    for item in getattr(self, name)
                    if str(item).strip()
                )),
            )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "route_key": self.route_key,
            "agent_definition": self.agent_definition,
            "capability_tags": list(self.capability_tags),
            "version_range": self.version_range,
            "environment_requirements": list(
                self.environment_requirements),
            "workspace_id": self.workspace_id,
            "runtime_release_id": self.runtime_release_id,
            "runtime_release_hash": self.runtime_release_hash,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls,
        raw: object,
    ) -> "TaskSelectionConstraints":
        value = raw if isinstance(raw, Mapping) else {}
        return cls(
            route_key=str(value.get("route_key") or ""),
            agent_definition=str(value.get("agent_definition") or ""),
            capability_tags=_runtime_string_tuple(
                value.get("capability_tags")),
            version_range=str(value.get("version_range") or ""),
            environment_requirements=_runtime_string_tuple(
                value.get("environment_requirements")),
            workspace_id=str(value.get("workspace_id") or ""),
            runtime_release_id=str(
                value.get("runtime_release_id") or ""),
            runtime_release_hash=str(
                value.get("runtime_release_hash") or ""),
            metadata=_runtime_mapping(value.get("metadata")),
        )

@dataclass(frozen=True)
class AcceptanceContractReference:
    """Reference to the existing ApplicationRequest acceptance contract."""

    contract_id: str
    version: str = ""
    digest: str = ""

    def __post_init__(self) -> None:
        for name in ("contract_id", "version", "digest"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.contract_id:
            raise ValueError(
                "AcceptanceContractReference.contract_id 不能为空")

    def to_dict(self) -> dict[str, object]:
        return {
            "contract_id": self.contract_id,
            "version": self.version,
            "digest": self.digest,
        }

    @classmethod
    def from_mapping(
        cls,
        raw: object,
    ) -> "AcceptanceContractReference":
        value = raw if isinstance(raw, Mapping) else {}
        return cls(
            contract_id=str(value.get("contract_id") or ""),
            version=str(value.get("version") or ""),
            digest=str(value.get("digest") or ""),
        )

def acceptance_contract_digest(acceptance: object) -> str:
    to_dict = getattr(acceptance, "to_dict", None)
    payload = to_dict() if callable(to_dict) else {}
    return hashlib.sha256(json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()

def _runtime_string_tuple(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray)
    ):
        values = value
    else:
        values = ()
    return tuple(dict.fromkeys(
        str(item).strip()
        for item in values
        if str(item).strip()
    ))

def _runtime_mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}

class DurabilityProfile(str, Enum):
    STRICT = "strict"
    BALANCED = "balanced"
    EPHEMERAL = "ephemeral"

@dataclass(frozen=True)
class RuntimeRetryPolicy:
    """Bounded retry behavior for one task."""

    max_attempts: int = 1
    backoff_seconds: float = 0.0
    max_backoff_seconds: float = 30.0
    retry_on_failure: bool = False
    retry_on_timeout: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "max_attempts", min(11, max(1, int(self.max_attempts))))
        object.__setattr__(
            self, "backoff_seconds", max(0.0, float(self.backoff_seconds)))
        object.__setattr__(
            self,
            "max_backoff_seconds",
            max(self.backoff_seconds, float(self.max_backoff_seconds)),
        )

    def delay_for(self, attempt: int) -> float:
        if self.backoff_seconds <= 0:
            return 0.0
        return float(min(
            self.max_backoff_seconds,
            self.backoff_seconds * (2 ** max(0, attempt - 1)),
        ))

@dataclass(frozen=True)
class RuntimeTask:
    """Provider-neutral task submitted to a production runtime."""

    turn_id: str
    message: str
    application: ApplicationRequest
    images: tuple[ImageRef, ...] = ()
    tool_allowlist: Optional[tuple[str, ...]] = None
    reminder_ids: tuple[str, ...] = ()
    identity: RuntimeIdentity = dataclass_field(default_factory=RuntimeIdentity)
    attribution: UsageAttribution = dataclass_field(
        default_factory=UsageAttribution)
    harness_release: HarnessReleaseIdentity = dataclass_field(
        default_factory=HarnessReleaseIdentity)
    retry_policy: RuntimeRetryPolicy = dataclass_field(
        default_factory=RuntimeRetryPolicy)
    sandbox: RuntimeSandboxBinding = dataclass_field(
        default_factory=RuntimeSandboxBinding)
    deadline_at: Optional[float] = None
    resume_from: Optional[RuntimeCheckpointRef] = None
    metadata: Mapping[str, object] = dataclass_field(default_factory=dict)
    agent_contract: Optional["AgentContract"] = None
    task_id: str = ""
    business_task_id: str = ""
    runtime_execution_id: str = ""
    attribution_status: AttributionStatus | str = (
        AttributionStatus.UNATTRIBUTED)
    parent_task_id: str = ""
    root_task_id: str = ""
    origin_session_id: str = ""
    call_id: str = ""
    idempotency_key: str = ""
    creator: str = ""
    executor: str = ""
    input_refs: tuple[RuntimeCheckpointRef, ...] = ()
    continuation: Optional[TaskContinuation] = None
    phase: Optional[TaskPhaseDescriptor] = None
    cancel_mode: TaskCancelMode | str = TaskCancelMode.COOPERATIVE
    environment: Optional[EnvironmentInstance] = None
    workspace_id: str = ""
    execution_epoch: int = 0
    fence_token: str = ""
    environment_template_id: str = ""
    environment_template_version: str = ""
    environment_template_digest: str = ""
    dependency_lock_digest: str = ""
    base_snapshot_id: str = ""
    reset_generation: int = 0
    responsibility_manifest: Optional[RuntimeResponsibilityManifest] = None
    execution_topology: Optional[ExecutionTopology] = None
    capability_grant: Optional[TaskCapabilityGrant] = None
    display_name: str = ""
    not_before: Optional[float] = None
    priority: TaskPriority | str = TaskPriority.NORMAL
    selection: TaskSelectionConstraints = dataclass_field(
        default_factory=TaskSelectionConstraints)
    acceptance_ref: Optional[AcceptanceContractReference] = None
    resume_on_restart: bool = False

    def __post_init__(self) -> None:
        for name in (
            "task_id", "business_task_id", "runtime_execution_id",
            "parent_task_id", "root_task_id", "origin_session_id",
            "call_id", "idempotency_key", "creator", "executor",
            "workspace_id", "fence_token",
            "environment_template_id", "environment_template_version",
            "environment_template_digest", "dependency_lock_digest",
            "base_snapshot_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        legacy_task_id = self.task_id
        if self.runtime_execution_id:
            runtime_execution_id = self.runtime_execution_id
            business_task_id = (
                self.business_task_id or self.attribution.business_task_id)
        else:
            business_task_id = (
                self.business_task_id
                or self.attribution.business_task_id
                or legacy_task_id
            )
            runtime_execution_id = legacy_task_id
        object.__setattr__(self, "business_task_id", business_task_id)
        object.__setattr__(
            self, "runtime_execution_id", runtime_execution_id)
        object.__setattr__(
            self, "task_id", runtime_execution_id or legacy_task_id)
        object.__setattr__(
            self,
            "attribution_status",
            AttributionStatus(
                AttributionStatus.ATTRIBUTED
                if business_task_id else AttributionStatus.UNATTRIBUTED
            ),
        )
        object.__setattr__(self, "turn_id", str(self.turn_id or ""))
        object.__setattr__(self, "message", str(self.message or ""))
        object.__setattr__(self, "images", tuple(self.images or ()))
        if self.tool_allowlist is not None:
            object.__setattr__(
                self, "tool_allowlist", tuple(self.tool_allowlist))
        object.__setattr__(
            self, "reminder_ids", tuple(self.reminder_ids or ()))
        object.__setattr__(
            self,
            "deadline_at",
            float(self.deadline_at) if self.deadline_at is not None else None,
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        phase = self.phase
        if isinstance(phase, Mapping):
            phase = TaskPhaseDescriptor.from_dict(phase)
        if phase is not None and not isinstance(
            phase, TaskPhaseDescriptor):
            raise TypeError("RuntimeTask.phase 类型无效")
        object.__setattr__(self, "phase", phase)
        object.__setattr__(
            self,
            "display_name",
            str(
                self.display_name
                or self.metadata.get("display_name")
                or self.metadata.get("task_name")
                or ""
            ).strip(),
        )
        object.__setattr__(
            self,
            "priority",
            TaskPriority(
                self.priority
                or self.metadata.get("priority")
                or TaskPriority.NORMAL
            ),
        )
        selection = self.selection
        if not isinstance(selection, TaskSelectionConstraints):
            selection = TaskSelectionConstraints.from_mapping(selection)
        object.__setattr__(self, "selection", selection)
        not_before = (
            self.not_before
            if self.not_before is not None
            else self.metadata.get("not_before")
        )
        try:
            object.__setattr__(
                self,
                "not_before",
                max(0.0, float(str(not_before)))
                if not_before is not None else None,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("RuntimeTask.not_before 必须是时间戳") from exc
        if (
            self.acceptance_ref is not None
            and not isinstance(
                self.acceptance_ref, AcceptanceContractReference)
        ):
            object.__setattr__(
                self,
                "acceptance_ref",
                AcceptanceContractReference.from_mapping(
                    self.acceptance_ref),
            )
        object.__setattr__(
            self,
            "resume_on_restart",
            bool(
                self.resume_on_restart
                or self.metadata.get("resume_on_restart") is True
            ),
        )
        workspace_id = (
            self.workspace_id
            or str(self.metadata.get("workspace_id") or "")
        )
        metadata_project_id = str(
            self.metadata.get("project_id") or "")
        base_project_id = (
            stable_project_id(
                workspace_id or ".",
                metadata_project_id,
            )
            if metadata_project_id or workspace_id else ""
        )
        explicit_project_id = (
            stable_project_id(
                workspace_id or ".",
                self.attribution.project_id,
            )
            if self.attribution.project_id else ""
        )
        object.__setattr__(
            self,
            "attribution",
            UsageAttribution(
                principal_id=self.identity.principal_id,
                tenant_id=self.identity.tenant_id,
                organization_id=self.identity.organization_id,
                project_id=base_project_id,
                workspace_id=workspace_id,
                agent_id=str(
                    self.metadata.get("agent_id")
                    or self.metadata.get("agent_definition")
                    or ""
                ),
                workload_id=str(
                    self.metadata.get("workload_id") or ""),
                task_id=business_task_id,
                task_type=str(
                    self.metadata.get("task_type") or ""),
                business_task_id=business_task_id,
                runtime_execution_id=runtime_execution_id,
                attribution_status=(
                    AttributionStatus.ATTRIBUTED
                    if business_task_id
                    else AttributionStatus.UNATTRIBUTED
                ),
            ).merged(
                project_id=explicit_project_id,
                workspace_id=self.attribution.workspace_id,
                agent_id=self.attribution.agent_id,
                workload_id=self.attribution.workload_id,
                task_id=self.attribution.task_id,
                task_type=self.attribution.task_type,
                business_task_id=(
                    business_task_id or self.attribution.business_task_id),
                runtime_execution_id=(
                    runtime_execution_id
                    or self.attribution.runtime_execution_id),
                attribution_status=(
                    AttributionStatus.ATTRIBUTED
                    if business_task_id
                    else AttributionStatus.UNATTRIBUTED
                ),
            ),
        )
        object.__setattr__(
            self, "input_refs", tuple(self.input_refs or ()))
        object.__setattr__(self, "cancel_mode", TaskCancelMode(self.cancel_mode))
        object.__setattr__(
            self, "execution_epoch", max(0, int(self.execution_epoch)))
        object.__setattr__(
            self, "reset_generation", max(0, int(self.reset_generation)))
        topology = self.execution_topology or (
            self.responsibility_manifest.topology
            if self.responsibility_manifest is not None
            else ExecutionTopology(
                metadata={"source": "RuntimeTask.default"})
        )
        responsibility = self.responsibility_manifest or (
            RuntimeResponsibilityManifest(
                harness_version=(
                    self.harness_release.release_hash
                    or self.harness_release.release_id),
                runtime_version=str(
                    self.harness_release.metadata.get(
                        "runtime_version", "")),
                topology=topology,
            )
        )
        object.__setattr__(self, "execution_topology", topology)
        object.__setattr__(
            self, "responsibility_manifest", responsibility)
        if self.environment is not None:
            environment_metadata = self.environment.metadata
            for field_name, metadata_key in (
                ("workspace_id", "workspace_id"),
                ("environment_template_id", "template_id"),
                ("environment_template_version", "template_version"),
                ("environment_template_digest", "template_digest"),
                ("dependency_lock_digest", "dependency_lock_digest"),
                ("base_snapshot_id", "base_snapshot_id"),
            ):
                if not getattr(self, field_name):
                    object.__setattr__(
                        self,
                        field_name,
                        str(environment_metadata.get(metadata_key) or ""),
                    )
            if not self.reset_generation:
                object.__setattr__(
                    self,
                    "reset_generation",
                    max(0, int(str(
                        environment_metadata.get(
                            "reset_generation") or 0))),
                )
            contract = self.sandbox.environment_contract(
                as_path(self.environment.workspace_root))
            if (
                self.environment.contract_digest
                and self.environment.contract_digest != contract.digest
            ):
                raise ValueError(
                    "RuntimeTask.environment 与 Sandbox Contract digest 不一致")
        if self.root_task_id and self.parent_task_id and not self.task_id:
            raise ValueError("有父子关系的 RuntimeTask 必须提供 task_id")
        if self.agent_contract is not None:
            if self.agent_contract.intent != self.application:
                raise ValueError(
                    "RuntimeTask.application 与 AgentContract.intent 不一致")
            if self.agent_contract.principal != self.identity:
                raise ValueError(
                    "RuntimeTask.identity 与 AgentContract.principal 不一致")
            if self.agent_contract.sandbox != self.sandbox:
                raise ValueError(
                    "RuntimeTask.sandbox 与 AgentContract.sandbox 不一致")
            if self.agent_contract.harness_release != self.harness_release:
                raise ValueError(
                    "RuntimeTask.harness_release 与 "
                    "AgentContract.harness_release 不一致")
            contract_tools = self.agent_contract.authority.allowed_tools
            if (
                contract_tools is not None
                and frozenset(self.tool_allowlist or ())
                != frozenset(contract_tools)
            ):
                raise ValueError(
                    "RuntimeTask.tool_allowlist 与 "
                    "AgentContract.authority.allowed_tools 不一致")

    @property
    def budget(self) -> TaskBudget:
        return self.application.budget

    @property
    def contract(self) -> "AgentContract":
        if self.agent_contract is None:
            raise RuntimeError("RuntimeTask 未绑定 AgentContract")
        return self.agent_contract

@dataclass(frozen=True)
class TaskSubmission:
    """Async API envelope around a RuntimeTask.

    The execution payload remains RuntimeTask.application. ``acceptance_ref``
    identifies that existing AcceptanceContract and never duplicates criteria.
    """

    name: str
    task: RuntimeTask
    acceptance_ref: AcceptanceContractReference
    not_before: Optional[float] = None
    priority: TaskPriority | str = TaskPriority.NORMAL
    selection: TaskSelectionConstraints = dataclass_field(
        default_factory=TaskSelectionConstraints)
    session_id: str = ""
    resume_on_restart: bool = False
    metadata: Mapping[str, object] = dataclass_field(default_factory=dict)

    def __post_init__(self) -> None:
        name = " ".join(str(self.name or "").split())
        if not name:
            raise ValueError("TaskSubmission.name 不能为空")
        object.__setattr__(self, "name", name)
        if not isinstance(self.task, RuntimeTask):
            raise TypeError("TaskSubmission.task 必须是 RuntimeTask")
        if not isinstance(
            self.acceptance_ref, AcceptanceContractReference):
            raise TypeError(
                "TaskSubmission.acceptance_ref 必须是 "
                "AcceptanceContractReference")
        object.__setattr__(self, "priority", TaskPriority(self.priority))
        selection = self.selection
        if not isinstance(selection, TaskSelectionConstraints):
            selection = TaskSelectionConstraints.from_mapping(selection)
        object.__setattr__(self, "selection", selection)
        object.__setattr__(
            self, "session_id", str(self.session_id or "").strip())
        object.__setattr__(
            self, "resume_on_restart", bool(self.resume_on_restart))
        if self.not_before is not None:
            object.__setattr__(
                self, "not_before", max(0.0, float(self.not_before)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        expected_digest = acceptance_contract_digest(
            self.task.application.acceptance)
        if (
            self.acceptance_ref.digest
            and self.acceptance_ref.digest != expected_digest
        ):
            raise ValueError(
                "TaskSubmission.acceptance_ref digest 与 "
                "RuntimeTask.application.acceptance 不一致")

    def to_runtime_task(self) -> RuntimeTask:
        if (
            self.session_id
            and self.task.origin_session_id
            and self.session_id != self.task.origin_session_id
        ):
            raise ValueError(
                "TaskSubmission.session_id 与 RuntimeTask.origin_session_id "
                "不一致")
        if (
            self.task.not_before is not None
            and self.not_before is not None
            and self.task.not_before != self.not_before
        ):
            raise ValueError(
                "TaskSubmission.not_before 与 RuntimeTask.not_before 不一致")
        return replace(
            self.task,
            display_name=self.name,
            not_before=(
                self.not_before
                if self.not_before is not None
                else self.task.not_before),
            priority=self.priority,
            selection=self.selection,
            acceptance_ref=self.acceptance_ref,
            resume_on_restart=self.resume_on_restart,
            origin_session_id=(
                self.session_id or self.task.origin_session_id),
            metadata={
                **dict(self.task.metadata),
                "task_submission": self.to_dict(),
            },
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "task_id": self.task.task_id,
            "task": {
                "turn_id": self.task.turn_id,
                "task_id": self.task.task_id,
                "business_task_id": self.task.business_task_id,
                "runtime_execution_id": self.task.runtime_execution_id,
                "origin_session_id": self.task.origin_session_id,
                "idempotency_key": self.task.idempotency_key,
            },
            "acceptance_ref": self.acceptance_ref.to_dict(),
            "not_before": self.not_before,
            "priority": TaskPriority(self.priority).value,
            "selection": self.selection.to_dict(),
            "session_id": self.session_id,
            "resume_on_restart": self.resume_on_restart,
            "metadata": dict(self.metadata),
        }

@dataclass(frozen=True)
class ArtifactIdentity:
    """Content-addressed artifact/version identity."""

    kind: str
    id: str
    version: str = ""
    digest: str = ""
    required: bool = True
    expected_digest: str = ""
    metadata: Mapping[str, object] = dataclass_field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", str(self.kind or "").strip())
        object.__setattr__(self, "id", str(self.id or "").strip())
        object.__setattr__(self, "version", str(self.version or "").strip())
        object.__setattr__(self, "digest", str(self.digest or "").strip())
        object.__setattr__(
            self, "expected_digest",
            str(self.expected_digest or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def artifact_id(self) -> str:
        return self.id
