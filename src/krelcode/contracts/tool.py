"""Provider-neutral Tool DTOs and execution contracts."""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import (
    Awaitable, Callable, Dict, FrozenSet, Mapping, Optional, Protocol, Sequence,
    Tuple,
    Union, runtime_checkable,
)

from ..core.messages import (
    ImageBlock,
    ResourceBlock,
    StructuredBlock,
    TextBlock,
    ToolResultBlock,
)
from krelcode.contracts.runtime_task import PermissionMode, RunMode
from krelcode.contracts.runtime_ports import RuntimeSnapshot
from .governance import GovernanceDecision
from .json import (
    JsonObject,
    ToolExecutionData,
    ensure_json_object,
)
from .safety import SandboxPort
from .service_ports import (
    LocalPolicyPort,
    PrincipalPort,
    PromptBenchmarkServicesPort,
    PromptFragmentRegistryPort,
    PromptReleasePipelinePort,
    ShellJobManagerPort,
)
from .loop import WaitCondition
from .external_event import ExternalEventPort
from .external_state import ExternalObjectRef
from krelcode.contracts.plan import PlanControlMode
from krelcode.contracts.plan_control import PlanControl
from .delegation import DelegationParentContext
from .credentials import CredentialBrokerPort
from .environment import EnvironmentContract
from .file_scan import FileScannerPort
from ..contracts.security_flow import OutboundDataGuardPort
from .agent_identity_lifecycle import AgentIdentityRegistryPort

# The abort primitive owns an ``asyncio.Event`` and the exception it raises, so
# both live in ``core``; the contract layer only re-exports them.
from ..core.abort import (  # noqa: E402  (kept next to the other imports)
    ActionInterrupted as ActionInterrupted,
    TurnAbortSignal as TurnAbortSignal,
)




@dataclass
class ToolResult:
    """工具执行结果；错误会回填给模型用于自我修正。"""

    content: str
    is_error: bool = False
    data: ToolExecutionData = field(default_factory=dict)
    blocks: Tuple[ToolResultBlock, ...] = ()

    @classmethod
    def from_blocks(
        cls,
        blocks: Tuple[ToolResultBlock, ...] | list[ToolResultBlock],
        *,
        is_error: bool = False,
        data: Optional[ToolExecutionData] = None,
    ) -> "ToolResult":
        normalized = tuple(blocks)
        text_parts = []
        for block in normalized:
            if isinstance(block, TextBlock):
                text_parts.append(block.text)
            elif isinstance(block, ImageBlock):
                text_parts.append(block.alt or f"[图片 {block.media_type}]")
            elif isinstance(block, ResourceBlock):
                label = block.name or block.uri
                detail = block.text or (
                    f"[二进制资源 {block.mime_type or 'application/octet-stream'}]"
                    if block.blob else "")
                text_parts.append(f"{label}\n{detail}".strip())
            elif isinstance(block, StructuredBlock):
                import json
                text_parts.append(json.dumps(
                    block.data, ensure_ascii=False, sort_keys=True))
        return cls(
            content="\n".join(part for part in text_parts if part),
            is_error=is_error,
            data=dict(data or {}),
            blocks=normalized,
        )

    def __post_init__(self) -> None:
        self.data = ensure_json_object(
            self.data, path="ToolResult.data")


class DurableToolStatus(str, Enum):
    """Observable lifecycle of one long-running tool operation."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"

    @property
    def terminal(self) -> bool:
        return self in {
            DurableToolStatus.SUCCEEDED,
            DurableToolStatus.FAILED,
            DurableToolStatus.CANCELLED,
        }

    @property
    def accepted(self) -> bool:
        return self in {
            DurableToolStatus.QUEUED,
            DurableToolStatus.RUNNING,
            DurableToolStatus.SUCCEEDED,
        }


@dataclass(frozen=True)
class DurableToolOperation:
    """Stable handle and latest observable state of a long-running tool."""

    operation_id: str
    tool_name: str
    request_digest: str = ""
    status: DurableToolStatus | str = DurableToolStatus.QUEUED
    external_ref: Optional[ExternalObjectRef] = None
    result: Optional[ToolResult] = None
    error: str = ""
    poll_after: float = 0.0
    deadline_at: Optional[float] = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "operation_id", "tool_name", "request_digest", "error",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.operation_id or not self.tool_name:
            raise ValueError(
                "DurableToolOperation 缺少 operation_id/tool_name")
        object.__setattr__(
            self, "status", DurableToolStatus(self.status))
        object.__setattr__(
            self, "poll_after", max(0.0, float(self.poll_after or 0.0)))
        if self.deadline_at is not None:
            object.__setattr__(
                self, "deadline_at", float(self.deadline_at))
        if self.result is not None and not isinstance(
            self.result, ToolResult
        ):
            raise TypeError("DurableToolOperation.result 必须是 ToolResult")
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def resolved_status(self) -> DurableToolStatus:
        return DurableToolStatus(self.status)

    def to_dict(self) -> dict[str, object]:
        return {
            "operation_id": self.operation_id,
            "tool_name": self.tool_name,
            "request_digest": self.request_digest,
            "status": DurableToolStatus(self.status).value,
            "external_ref": (
                self.external_ref.to_dict()
                if self.external_ref is not None else None
            ),
            "error": self.error,
            "poll_after": self.poll_after,
            "deadline_at": self.deadline_at,
            "metadata": dict(self.metadata),
        }


@runtime_checkable
class DurableTool(Protocol):
    """Optional lifecycle for tools whose work outlives one response."""

    name: str
    description: str
    parameters: JsonObject

    async def start(
        self,
        args: JsonObject,
        ctx: "ToolContext",
    ) -> DurableToolOperation: ...

    async def inspect(
        self,
        operation_id: str,
        ctx: "ToolContext",
    ) -> DurableToolOperation: ...

    async def resume(
        self,
        operation_id: str,
        ctx: "ToolContext",
    ) -> DurableToolOperation: ...

    async def cancel(
        self,
        operation_id: str,
        ctx: "ToolContext",
    ) -> DurableToolOperation: ...


class ToolTier(str, Enum):
    CORE = "core"
    DISCOVERABLE = "discoverable"
    DEFERRED = "deferred"


@dataclass(frozen=True)
class ToolCatalogMatch:
    name: str
    description: str
    tier: ToolTier
    source: str
    read_only: bool
    loaded: bool


class ToolCatalog(Protocol):
    def search_catalog(
        self, query: str, *, limit: int = 5,
    ) -> Tuple[ToolCatalogMatch, ...]:
        ...

    def load_tools(self, names: Sequence[str]) -> Tuple[str, ...]:
        ...

    def restrict_to(self, names: Sequence[str]) -> None:
        ...


@dataclass(frozen=True)
class CommandDescriptor:
    name: str
    description: str = ""
    kind: str = "command"
    source: str = "builtin"


@runtime_checkable
class FileVersionRegistryPort(Protocol):
    """Session-scoped record of the file content the agent last observed.

    The registry never enters model context: it exists so a later write can
    detect that the file changed underneath the agent. Implementations must be
    isolated per session (one ``AgentLoop``), not shared globally.
    """

    def get(self, path: str) -> Optional[str]:
        """Return the recorded digest for an absolute workspace path."""

    def record(self, path: str, digest: str) -> None:
        """Record the digest observed after a successful read or write."""

    def forget(self, path: str) -> None:
        """Drop a record when the file no longer exists."""


@dataclass(frozen=True)
class ToolServices:
    commands: Tuple[CommandDescriptor, ...] = ()
    mcp_servers: Tuple[str, ...] = ()
    external_events: Optional[ExternalEventPort] = None
    credentials: Optional[CredentialBrokerPort] = None
    outbound_data_guard: Optional[OutboundDataGuardPort] = None
    file_scanner: Optional[FileScannerPort] = None
    agent_identity_registry: Optional[AgentIdentityRegistryPort] = None
    file_versions: Optional[FileVersionRegistryPort] = None

    def has_command(self, name: str) -> bool:
        normalized = name if name.startswith("/") else f"/{name}"
        return any(command.name == normalized for command in self.commands)


ProgressEmitter = Callable[[str, Dict[str, object]], Union[None, Awaitable[None]]]
OutputEmitter = Callable[[str, str], Union[None, Awaitable[None]]]
InputRequester = Callable[
    [str, Tuple[str, ...], bool], Awaitable[Optional[str]]]
PlanEmitter = Callable[
    [Tuple[str, ...], Tuple[str, ...], int, str],
    Union[None, Awaitable[None]],
]
DurableOperationRecorder = Callable[
    ["DurableToolOperation"],
    Awaitable[None],
]


@dataclass
class ToolContext:
    """工具执行环境的数据契约；具体 Sandbox 由适配层注入。"""

    workspace_root: Path
    sandbox: Optional[SandboxPort] = None
    sandbox_enabled: bool = True
    tool_descriptor: Optional["ToolDescriptor"] = None
    runtime: RuntimeSnapshot = field(default_factory=RuntimeSnapshot)
    services: ToolServices = field(default_factory=ToolServices)
    abort: TurnAbortSignal = field(default_factory=TurnAbortSignal)
    progress_emitter: Optional[ProgressEmitter] = field(
        default=None, repr=False)
    output_emitter: Optional[OutputEmitter] = field(default=None, repr=False)
    input_requester: Optional[InputRequester] = field(default=None, repr=False)
    plan_emitter: Optional[PlanEmitter] = field(default=None, repr=False)
    plan_control: Optional[PlanControl] = field(default=None, repr=False)
    plan_control_mode: PlanControlMode | str = PlanControlMode.TODO
    plan_control_emitter: Optional[
        Callable[[PlanControl], Awaitable[None]]
    ] = field(default=None, repr=False)
    delegation_parent: Optional[DelegationParentContext] = field(
        default=None, repr=False)
    delegation_usage_recorder: Optional[
        Callable[[Mapping[str, float]], None]
    ] = field(default=None, repr=False)
    skill_allowlist: Optional[FrozenSet[str]] = field(
        default=None, repr=False)
    shell_jobs: Optional[ShellJobManagerPort] = field(
        default=None, repr=False)
    tool_catalog: Optional[ToolCatalog] = field(default=None, repr=False)
    prompt_registry: Optional[PromptFragmentRegistryPort] = field(
        default=None, repr=False)
    prompt_release_pipeline: Optional[PromptReleasePipelinePort] = field(
        default=None, repr=False)
    prompt_benchmark_services: Optional[PromptBenchmarkServicesPort] = field(
        default=None, repr=False)
    local_policy: Optional[LocalPolicyPort] = field(
        default=None, repr=False)
    principal: Optional[PrincipalPort] = field(default=None, repr=False)
    principal_digest: str = ""
    delegation_id: str = ""
    delegation_digest: str = ""
    governance_decision: Optional[GovernanceDecision] = field(
        default=None, repr=False)
    waiting_emitter: Optional[
        Callable[[WaitCondition], Awaitable[None]]
    ] = field(default=None, repr=False)
    resume_emitter: Optional[
        Callable[[str], Awaitable[None]]
    ] = field(default=None, repr=False)
    durable_operation_recorder: Optional[DurableOperationRecorder] = field(
        default=None, repr=False)
    environment: Optional[EnvironmentContract] = None
    environment_id: str = ""
    idempotency_key: str = ""
    container_session: Optional[Mapping[str, object]] = field(
        default=None, repr=False)
    container_session_manager: Optional[object] = field(
        default=None, repr=False)

    def __post_init__(self) -> None:
        if not self.sandbox_enabled:
            self.sandbox = None
        self.environment_id = str(self.environment_id or "").strip()
        self.idempotency_key = str(self.idempotency_key or "").strip()

    async def emit_progress(
        self,
        message: str,
        data: Optional[Dict[str, object]] = None,
    ) -> None:
        if self.progress_emitter is None:
            return
        pending = self.progress_emitter(message, dict(data or {}))
        if inspect.isawaitable(pending):
            await pending

    async def emit_output(self, text: str, stream: str = "stdout") -> None:
        if not text or self.output_emitter is None:
            return
        pending = self.output_emitter(text, stream)
        if inspect.isawaitable(pending):
            await pending

    async def request_user_input(
        self,
        prompt: str,
        options: Tuple[str, ...] = (),
        *,
        allow_free_text: bool = True,
    ) -> Optional[str]:
        if self.input_requester is None:
            return None
        return await self.input_requester(prompt, tuple(options), allow_free_text)

    async def emit_plan(
        self,
        items: Tuple[str, ...],
        statuses: Tuple[str, ...],
        active_index: int = -1,
        explanation: str = "",
    ) -> None:
        if self.plan_emitter is None:
            return
        pending = self.plan_emitter(
            tuple(items), tuple(statuses), active_index, explanation)
        if inspect.isawaitable(pending):
            await pending

    async def emit_plan_control(self, control: PlanControl) -> None:
        if self.plan_control_emitter is None:
            return
        await self.plan_control_emitter(control)

    async def emit_waiting(self, condition: WaitCondition) -> None:
        if self.waiting_emitter is None:
            return
        await self.waiting_emitter(condition)

    async def emit_resumed(self, request_id: str) -> None:
        if self.resume_emitter is None:
            return
        await self.resume_emitter(request_id)

    async def record_durable_operation(
        self,
        operation: "DurableToolOperation",
    ) -> None:
        if self.durable_operation_recorder is None:
            return
        await self.durable_operation_recorder(operation)


class Tool(Protocol):
    name: str
    description: str
    parameters: JsonObject

    async def execute(self, args: JsonObject, ctx: ToolContext) -> ToolResult:
        ...


class ToolSource(str, Enum):
    BUILTIN = "builtin"
    SKILL = "skill"
    SUBAGENT = "subagent"
    MCP = "mcp"
    PLUGIN = "plugin"


class ToolExecutionRuntime(str, Enum):
    """Concrete execution tier selected before a tool is invoked."""

    LOCAL = "local"
    MCP = "mcp"
    SANDBOX = "sandbox"
    REMOTE = "remote"


class SideEffectKind(str, Enum):
    NONE = "none"
    FILE_MUTATION = "file_mutation"
    PROCESS = "process"
    NETWORK = "network"
    EXTERNAL_STATE = "external_state"


@dataclass(frozen=True)
class ToolSideEffectContract:
    """Replay and compensation semantics for one tool invocation."""

    kind: SideEffectKind | str = SideEffectKind.NONE
    replay_safe: bool = True
    idempotent: bool = True
    preflight_check: str = ""
    compensation: str = ""
    compensation_tool: str = ""
    compensation_arguments: Mapping[str, object] = field(default_factory=dict)
    compensation_idempotent: bool = False
    auto_compensate: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)
    idempotency_capability: str = "none"
    idempotency_scope: str = ""
    capability_verified_at: float = 0.0
    authoritative_system: str = ""
    authoritative_object_type: str = ""
    authoritative_query: Mapping[str, object] = field(default_factory=dict)
    operation_id_argument: str = ""
    operation_id_result_field: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", SideEffectKind(self.kind))
        object.__setattr__(self, "replay_safe", bool(self.replay_safe))
        object.__setattr__(self, "idempotent", bool(self.idempotent))
        capability = str(
            self.idempotency_capability or "none").strip().lower()
        if capability not in {"none", "request_key", "native"}:
            raise ValueError(
                "ToolSideEffectContract.idempotency_capability "
                f"unsupported: {capability}")
        object.__setattr__(self, "idempotency_capability", capability)
        object.__setattr__(
            self,
            "idempotency_scope",
            str(self.idempotency_scope or "").strip(),
        )
        object.__setattr__(
            self,
            "capability_verified_at",
            max(0.0, float(self.capability_verified_at)),
        )
        for name in (
            "authoritative_system",
            "authoritative_object_type",
            "operation_id_argument",
            "operation_id_result_field",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self,
            "authoritative_query",
            MappingProxyType(dict(self.authoritative_query)),
        )
        object.__setattr__(
            self, "preflight_check", str(self.preflight_check or ""))
        object.__setattr__(
            self, "compensation", str(self.compensation or ""))
        object.__setattr__(
            self,
            "compensation_tool",
            str(self.compensation_tool or "").strip(),
        )
        object.__setattr__(
            self,
            "compensation_arguments",
            MappingProxyType(dict(self.compensation_arguments)),
        )
        object.__setattr__(
            self, "compensation_idempotent", bool(self.compensation_idempotent))
        object.__setattr__(
            self, "auto_compensate", bool(self.auto_compensate))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


#: 尚未声明 ``network_access`` 的存量网络工具名。
#: 新工具必须在类上声明 ``network_access = True``；本清单只允许缩小。
LEGACY_NETWORK_TOOLS: FrozenSet[str] = frozenset({
    "web_fetch", "web_search",
    "browser_open", "browser_click", "browser_snapshot",
    "browser_download", "browser_close",
})


@dataclass(frozen=True)
class ToolDescriptor:
    source: ToolSource = ToolSource.BUILTIN
    mcp_server: Optional[str] = None
    read_only: bool = False
    #: 该工具可以发起网络请求。只读权限模式据此拒绝"只读但联网"的调用：
    #: readOnlyHint 是展示元数据，不是"没有副作用"的证据。
    network_access: bool = False
    required_feature: Optional[str] = None
    run_modes: Optional[FrozenSet[RunMode]] = None
    plugin_name: Optional[str] = None
    tier: Optional[ToolTier] = None
    search_terms: Tuple[str, ...] = ()
    execution_runtime: Optional[ToolExecutionRuntime] = None
    side_effect: ToolSideEffectContract = field(
        default_factory=ToolSideEffectContract)
    version: str = "1"
    output_schema: Mapping[str, object] = field(default_factory=dict)
    timeout_seconds: float = 0.0
    data_sensitivity: str = "internal"
    metadata: Mapping[str, object] = field(default_factory=dict)
    implementation_digest: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "source", ToolSource(self.source))
        object.__setattr__(self, "network_access", bool(self.network_access))
        object.__setattr__(
            self, "version", str(self.version or "1").strip())
        tier = self.tier
        if tier is None:
            tier = (
                ToolTier.DEFERRED
                if self.source in {ToolSource.MCP, ToolSource.PLUGIN}
                else ToolTier.CORE
            )
        object.__setattr__(self, "tier", ToolTier(tier))
        if self.run_modes is not None:
            object.__setattr__(
                self,
                "run_modes",
                frozenset(RunMode(mode) for mode in self.run_modes),
            )
        raw_terms = self.search_terms
        if isinstance(raw_terms, str):
            raw_terms = (raw_terms,)
        object.__setattr__(
            self,
            "search_terms",
            tuple(dict.fromkeys(
                str(term).strip().casefold()
                for term in (raw_terms or ())
                if str(term).strip()
            )),
        )
        if self.execution_runtime is not None:
            object.__setattr__(
                self,
                "execution_runtime",
                ToolExecutionRuntime(self.execution_runtime),
            )
        object.__setattr__(
            self, "output_schema", MappingProxyType(dict(self.output_schema)))
        object.__setattr__(
            self, "timeout_seconds",
            max(0.0, float(self.timeout_seconds or 0.0)))
        object.__setattr__(
            self,
            "data_sensitivity",
            str(self.data_sensitivity or "internal").strip().lower(),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        object.__setattr__(
            self,
            "implementation_digest",
            str(self.implementation_digest or "").strip(),
        )

    @property
    def resolved_execution_runtime(self) -> ToolExecutionRuntime:
        if self.execution_runtime is not None:
            return self.execution_runtime
        if self.source is ToolSource.MCP:
            return ToolExecutionRuntime.MCP
        if self.source is ToolSource.SUBAGENT:
            return ToolExecutionRuntime.REMOTE
        return ToolExecutionRuntime.LOCAL

    @classmethod
    def from_tool(
        cls,
        tool: "Tool",
        *,
        source: ToolSource = ToolSource.BUILTIN,
        mcp_server: Optional[str] = None,
    ) -> "ToolDescriptor":
        source = ToolSource(source)
        read_only = bool(getattr(tool, "read_only", False))
        side_effect = getattr(tool, "side_effect_contract", None)
        if not isinstance(side_effect, ToolSideEffectContract):
            side_effect = _default_side_effect_contract(
                tool.name, read_only=read_only)
        return cls(
            version=str(getattr(tool, "prompt_version", "") or "1"),
            source=source,
            mcp_server=mcp_server,
            read_only=read_only,
            network_access=_network_access(tool, side_effect),
            required_feature=getattr(tool, "required_feature", None),
            run_modes=getattr(tool, "run_modes", None),
            plugin_name=getattr(tool, "plugin_name", None),
            tier=getattr(tool, "tool_tier", None),
            search_terms=getattr(tool, "search_terms", ()),
            execution_runtime=getattr(tool, "execution_runtime", None),
            output_schema=getattr(tool, "output_schema", {}),
            timeout_seconds=float(getattr(tool, "timeout_seconds", 0.0) or 0.0),
            data_sensitivity=str(
                getattr(tool, "data_sensitivity", "") or "internal"),
            metadata=getattr(tool, "descriptor_metadata", {}),
            implementation_digest=str(
                getattr(tool, "implementation_digest", "") or ""),
            side_effect=side_effect,
        )


def _network_access(
    tool: "Tool",
    side_effect: ToolSideEffectContract,
) -> bool:
    """网络可达性的唯一推导点：显式声明 > 副作用契约 > 存量名单。"""
    declared = getattr(tool, "network_access", None)
    if declared is not None:
        return bool(declared)
    if SideEffectKind(side_effect.kind) is SideEffectKind.NETWORK:
        return True
    return str(getattr(tool, "name", "")) in LEGACY_NETWORK_TOOLS


def _default_side_effect_contract(
    tool_name: str,
    *,
    read_only: bool,
) -> ToolSideEffectContract:
    if read_only:
        return ToolSideEffectContract()
    if tool_name in {
        "write_file", "edit_file", "replace_all", "apply_patch",
        "notebook_edit", "database_migration_apply",
    }:
        return ToolSideEffectContract(
            kind=SideEffectKind.FILE_MUTATION,
            replay_safe=False,
            idempotent=False,
            preflight_check="inspect current file content",
            compensation="restore checkpoint or version-control content",
            compensation_tool="request_human_compensation",
            compensation_idempotent=True,
        )
    if tool_name in {
        "run_command", "run_skill_script", "job_start", "job_kill",
    }:
        return ToolSideEffectContract(
            kind=SideEffectKind.PROCESS,
            replay_safe=False,
            idempotent=False,
            preflight_check="inspect prior process/job result",
            compensation="stop or reverse the process-side effect if possible",
            compensation_tool="request_human_compensation",
            compensation_idempotent=True,
        )
    return ToolSideEffectContract(
        kind=SideEffectKind.EXTERNAL_STATE,
        replay_safe=False,
        idempotent=False,
        preflight_check="query authoritative external state before replay",
        compensation="apply domain-specific compensating action",
        compensation_tool="request_human_compensation",
        compensation_idempotent=True,
    )

def local_read_only_tool(source: object, read_only: bool) -> bool:
    """Only built-in/local read-only tools satisfy read-only permission modes.

    MCP is remote by definition, plugin code executes in-process without the
    tool sandbox, and subagent tools are remote.  Their readOnly hints are
    display metadata, not local security evidence.
    """
    return bool(
        read_only
        and source not in {
            ToolSource.MCP,
            ToolSource.PLUGIN,
            ToolSource.SUBAGENT,
        }
    )


__all__ = [
    "ActionInterrupted",
    "CommandDescriptor",
    "DurableOperationRecorder",
    "DurableTool",
    "DurableToolOperation",
    "DurableToolStatus",
    "PermissionMode",
    "ProgressEmitter",
    "InputRequester",
    "OutputEmitter",
    "PlanEmitter",
    "RunMode",
    "RuntimeSnapshot",
    "Tool",
    "ToolCatalog",
    "ToolCatalogMatch",
    "ToolContext",
    "LEGACY_NETWORK_TOOLS",
    "ToolDescriptor",
    "ToolExecutionRuntime",
    "ToolResult",
    "ToolServices",
    "ToolSource",
    "ToolTier",
    "TurnAbortSignal",
    "FileVersionRegistryPort",
    "local_read_only_tool",
]
