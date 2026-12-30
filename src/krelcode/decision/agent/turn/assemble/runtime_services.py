"""Typed service container owned by one long-lived ``AgentLoop``.

Runtime *state* changes with every turn (history, prompt plans, queue handles).
Runtime *services* are stable resources with a lifecycle longer than a turn
(provider, tools, stores, registries, MCP and session services).  Keeping the
two together behind a dynamic dictionary made dependencies impossible to
discover with the type checker.

This module introduces the explicit service boundary used by new code.  Legacy
``loop.<service>`` attributes are routed here by :class:`RuntimeStateHost` while
the remaining call sites migrate incrementally.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from krelcode.core.input_inbox import InputInbox
from krelcode.core.fsutils import InMemoryFileVersionRegistry
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Optional,
    Protocol,
    Sequence,
)

from .runtime_ports import (
    ContextAssemblerPort,
    PromptAssemblerPort,
    ReminderCatalogPort,
    ToolMicrocompactorPort,
    WorkingContextPort,
)

if TYPE_CHECKING:
    from krelcode.decision.agent.context.compression import ContextManager
    from krelcode.decision.agent.context.context_checkpoint import ContextCheckpointCoordinator, ContextCheckpointStore
    from krelcode.decision.agent.prompt.fragments import PromptFragmentRegistry
    from krelcode.decision.agent.prompt.prompt_surface import PromptSurfaceRegistry
    from krelcode.decision.agent.rules import RuleLoader
    from krelcode.core.events import EventBus
    from krelcode.core.hooks import HookPort
    from krelcode.core.interactions import UserInputPort
    from krelcode.core.redact import SecretRedactor
    from krelcode.contracts.service_ports import LocalPolicyPort, PrincipalPort
    from krelcode.contracts.knowledge_index import KnowledgeServicePort
    from krelcode.contracts.tool import RuntimeSnapshot, ToolContext, ToolResult
    from krelcode.contracts.artifact import ArtifactStorePort
    from krelcode.core.messages import ImageRef
    from krelcode.contracts.workspace import WorkspaceStorePort
    from krelcode.contracts.governance import ControlPlanePort
    from krelcode.contracts.tool_execution import ExecutionRuntimePort
    from krelcode.decision.llm.base import LLMProvider
    from krelcode.contracts.approvals import ApprovalPolicy
    from krelcode.contracts.tool_catalog_control import ToolRegistryPort
    from krelcode.contracts.gateway_ports import GatewayQuotaPort
    from krelcode.decision.agent.context.context_assembler import ContextAssembler
    from krelcode.decision.agent.context.tool_microcompact import ToolMicrocompactor
    from krelcode.decision.agent.context.working_context import WorkingContextStore
    from krelcode.decision.agent.prompt.prompt_assembler import PromptAssembler
    from krelcode.decision.agent.turn.assemble.reminders import ReminderCatalog



class MemoryEntryServicePort(Protocol):
    @property
    def id(self) -> str: ...

    @property
    def text(self) -> str: ...


class MemoryServicePort(Protocol):
    """Methods consumed from the session-scoped memory service.

    ``memory`` is intentionally described structurally because ``agent`` must
    not import the concrete ``session`` implementation.
    """

    redactor: Optional["SecretRedactor"]

    def bind_session(self, session_id: str) -> None: ...

    def copy_session(self, source: str, target: str) -> bool: ...

    def search(
        self,
        query: str,
        *,
        limit: int = 8,
    ) -> Sequence[MemoryEntryServicePort]: ...


class MediaMemoryServicePort(Protocol):
    """Artifact-backed media ingestion used at turn/tool boundaries."""

    def ingest_image_refs(
        self,
        images: Sequence["ImageRef"],
        *,
        related_text: str = "",
        task_id: str = "",
        turn_id: str = "",
        session_id: str = "",
        project_id: str = "",
        principal_id: str = "",
    ) -> tuple[object, ...]: ...

    def ingest_tool_result(
        self,
        result: "ToolResult",
        *,
        tool_name: str = "",
        task_id: str = "",
        turn_id: str = "",
        tool_call_id: str = "",
        session_id: str = "",
        project_id: str = "",
        principal_id: str = "",
    ) -> tuple[object, ...]: ...


class SessionRecorderPort(Protocol):
    @property
    def path(self) -> Path: ...

    @property
    def metadata(self) -> dict[str, object]: ...

    def detach(self) -> None: ...

    def flush_history(self, *, turn_id: str = "") -> None: ...

    @property
    def current_entry_id(self) -> str: ...

    def update_metadata(self, **metadata: Any) -> None: ...

    def record_rewind(
        self,
        *,
        target_index: int,
        target_turn_id: str,
        removed_turns: int,
        restored: int = 0,
        deleted: int = 0,
        keep_messages: Optional[int] = None,
    ) -> None: ...

    def record_branch_summary(
        self,
        summary: str,
        *,
        from_turn: str = "",
        to_turn: str = "",
    ) -> None: ...


class SkillServicePort(Protocol):
    def prompt_index(self) -> str: ...

    def apply_to_prompt(self, prompt: str) -> str: ...

    def update_runtime_context(
        self,
        *,
        available_tools: Optional[Iterable[str]] = None,
        model: Optional[str] = None,
        principal_id: Optional[str] = None,
        project_id: Optional[str] = None,
        session_id: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> None: ...



class PluginServicePort(Protocol):
    @property
    def mcp_servers(self) -> Mapping[str, object]: ...

    def status_lines(self) -> list[str]: ...

    def reload(self) -> object | Awaitable[object]: ...


class AgentDefinitionViewPort(Protocol):
    """Read-only identity exposed by one subagent definition."""

    @property
    def name(self) -> str: ...

    @property
    def description(self) -> str: ...

    @property
    def system_prompt(self) -> str: ...

    @property
    def allowed_tools(self) -> Sequence[str]: ...

    @property
    def source(self) -> str: ...

    @property
    def model(self) -> str: ...

    @property
    def permission_mode(self) -> str: ...

    @property
    def mcp_servers(self) -> Optional[Sequence[str]]: ...

    @property
    def inherit_project_rules(self) -> bool: ...


class AgentDefinitionServicePort(Protocol):
    """Read-only subagent definition registry."""

    def list(self) -> Sequence[AgentDefinitionViewPort]: ...


class MCPServicePort(Protocol):
    def status(self) -> list[object]: ...

    async def close_all(self) -> None: ...


class CommandServicePort(Protocol):
    def names(self) -> tuple[str, ...]: ...


class LspServicePort(Protocol):
    def status_lines(self) -> Sequence[str]: ...

    async def close(self) -> None: ...


class WebOptionsServicePort(Protocol):
    enabled: bool
    timeout: float
    max_bytes: int
    allow_private: bool
    allowed_ports: Collection[int]
    search_enabled: bool
    search_provider: str
    search_api_key_env: str


class WebRuntimeServicePort(Protocol):
    options: WebOptionsServicePort


class BrowserOptionsServicePort(Protocol):
    enabled: bool
    max_sessions: int


class BrowserRuntimeServicePort(Protocol):
    options: BrowserOptionsServicePort

    @property
    def backend_name(self) -> str: ...

    @property
    def capabilities(self) -> Collection[str]: ...

    @property
    def session_ids(self) -> tuple[str, ...]: ...


class OutputStyleEntryServicePort(Protocol):
    name: str
    content: str
    description: str
    scope: str
    path: Optional[Path]
    source: str
    keep_coding_instructions: bool


class OutputStyleServicePort(Protocol):
    @property
    def styles(self) -> Sequence[OutputStyleEntryServicePort]: ...

    def get(self, name: str) -> Optional[OutputStyleEntryServicePort]: ...

    def reload(self) -> object: ...

    def select(self, name: str) -> Optional[OutputStyleEntryServicePort]: ...

    def apply_to_registry(self, registry: object) -> None: ...

    def status_lines(self) -> Sequence[str]: ...


class RuntimeServiceBinderPort(Protocol):
    @property
    def redactor(self) -> "SecretRedactor": ...

    def add_secret(self, secret: Optional[str]) -> None: ...

    def add_secrets(self, secrets: Sequence[str]) -> None: ...


class ExtensionRegistryServicePort(Protocol):
    def status_lines(
        self,
        *,
        kind: Optional[str] = None,
        source: str = "",
    ) -> Sequence[str]: ...


class TelemetryPreferencesServicePort(Protocol):
    mode: str
    endpoint: str


class TelemetryConfigServicePort(Protocol):
    mode: str


class TelemetryServicePort(Protocol):
    config: TelemetryConfigServicePort

    def set_identity(self, provider: str, model: str) -> None: ...

    def status(self) -> Mapping[str, object]: ...

    def enable(
        self,
        mode: str = "local",
        *,
        endpoint: str = "",
        sample_rate: Optional[float] = None,
    ) -> TelemetryPreferencesServicePort: ...

    def disable(self) -> TelemetryPreferencesServicePort: ...

    def summary(self) -> Mapping[str, object]: ...

    def export(self, destination: Path) -> Path: ...

    def clear(self) -> bool: ...

    async def flush(self, *, max_batches: int = 20) -> int: ...


ExtensionRefresh = Callable[[], object | Awaitable[object]]


@dataclass(slots=True)
class CoreRuntimeServices:
    """Provider, tools and turn-independent safety primitives."""

    llm: "LLMProvider"
    registry: "ToolRegistryPort"
    control_plane: Optional["ControlPlanePort"]
    execution_runtime: "ExecutionRuntimePort"
    tool_context: "ToolContext"
    bus: "EventBus"
    policy: Optional["ApprovalPolicy"] = None
    redactor: Optional["SecretRedactor"] = None
    hook_port: Optional["HookPort"] = None
    user_input_port: Optional["UserInputPort"] = None
    runtime_snapshot_provider: Optional[
        Callable[["RuntimeSnapshot"], "RuntimeSnapshot"]
    ] = None
    # 只读运行时快照端口（/status、daemon status、doctor 共用同一份投影）。
    # session/daemon/entrypoints 不能 import runtime，因此由 bootstrap 注入。
    runtime_snapshot_port: Optional[object] = None
    artifact_store: Optional["ArtifactStorePort"] = None
    workspace_store: Optional["WorkspaceStorePort"] = None
    #: ProgressMonitor 阈值配置（来自 [runtime].progress_*，bootstrap 注入）
    progress_config: Optional[Mapping[str, object]] = None
    #: 周期调度器快照投影（bootstrap 注入；未接线为 None）
    schedule_metrics_provider: Optional[
        Callable[[], Optional[Mapping[str, object]]]
    ] = None
    #: 单用户进程级 Gateway 配额（LLM/MCP/Agent 共享；bootstrap 注入）
    gateway_quota: Optional["GatewayQuotaPort"] = None
    #: 解析后的 Gateway 运行模式（local/service/distributed）
    gateway_mode: str = "local"
    #: Provider-native 离线 batch runner（仅后台纯请求；bootstrap 注入）
    offline_batch_runner: Optional[object] = None


@dataclass(slots=True)
class ContextRuntimeServices:
    """Stable context assembly, persistence and rule-loading services."""

    manager: Optional["ContextManager"]
    assembler: ContextAssemblerPort
    working_context: WorkingContextPort
    tool_microcompactor: ToolMicrocompactorPort
    reminder_catalog: ReminderCatalogPort
    checkpoint: Optional["ContextCheckpointStore"] = None
    checkpoint_coordinator: Optional["ContextCheckpointCoordinator"] = None
    rule_loader: Optional["RuleLoader"] = None
    directory_rule_source: object | None = None
    knowledge: Optional["KnowledgeServicePort"] = None


@dataclass(slots=True)
class PromptRuntimeServices:
    """Prompt assembly and discovery services."""

    assembler: PromptAssemblerPort
    surface_registry: "PromptSurfaceRegistry"
    registry: Optional["PromptFragmentRegistry"] = None


@dataclass(slots=True)
class ExtensionRuntimeServices:
    """Installed extension and platform adapters with long-lived state."""

    skills: Optional[SkillServicePort] = None
    plugins: Optional[PluginServicePort] = None
    commands: Optional[CommandServicePort] = None
    agents: Optional[AgentDefinitionServicePort] = None
    mcp: Optional[MCPServicePort] = None
    custom_commands: object | None = None
    output_styles: Optional[OutputStyleServicePort] = None
    lsp: Optional[LspServicePort] = None
    web: Optional[WebRuntimeServicePort] = None
    browser: Optional[BrowserRuntimeServicePort] = None
    auto_memory: object | None = None
    telemetry: Optional[TelemetryServicePort] = None
    auditor: object | None = None
    extension_registry: Optional[ExtensionRegistryServicePort] = None
    base_skill_paths: tuple[str, ...] = ()
    extension_refresh: Optional[ExtensionRefresh] = None
    plugin_reload: Optional[ExtensionRefresh] = None
    custom_commands_reload: Optional[ExtensionRefresh] = None
    notebook_options: object | None = None
    migration_options: object | None = None
    status_line_renderer: object | None = None
    prompt_release_pipeline: object | None = None
    prompt_release_approval_service: object | None = None
    runtime_service_binder: object | None = None
    runtime_services: object | None = None


@dataclass(slots=True)
class SessionRuntimeServices:
    """Session persistence and authorization services."""

    memory: Optional[MemoryServicePort] = None
    media_memory: Optional[MediaMemoryServicePort] = None
    recorder: Optional[SessionRecorderPort] = None
    principal: Optional["PrincipalPort"] = None
    local_policy: Optional["LocalPolicyPort"] = None
    # 排队输入的单一收件箱（steering / follow_up 的意图与去向）。
    # 放在 core，agent 与 session 都能看见；由 bootstrap 装配一次。
    input_inbox: Optional["InputInbox"] = None
    #: 载入会话时修复掉的条数（restore 写、setup_session 读并落 repair 条目）
    pending_repair_dropped: int = 0


@dataclass(slots=True)
class AgentServices:
    """Typed, concern-grouped services shared by one agent lifecycle."""

    core: CoreRuntimeServices
    context: ContextRuntimeServices
    prompt: PromptRuntimeServices
    extensions: ExtensionRuntimeServices
    session: SessionRuntimeServices


__all__ = [
    "build_agent_services",
    "AgentDefinitionServicePort",
    "AgentDefinitionViewPort",
    "AgentServices",
    "BrowserOptionsServicePort",
    "BrowserRuntimeServicePort",
    "CommandServicePort",
    "ContextRuntimeServices",
    "CoreRuntimeServices",
    "ExtensionRefresh",
    "ExtensionRegistryServicePort",
    "ExtensionRuntimeServices",
    "LspServicePort",
    "MCPServicePort",
    "MemoryEntryServicePort",
    "MemoryServicePort",
    "MediaMemoryServicePort",
    "PluginServicePort",
    "RuntimeServiceBinderPort",
    "OutputStyleEntryServicePort",
    "OutputStyleServicePort",
    "PromptRuntimeServices",
    "SessionRecorderPort",
    "SessionRuntimeServices",
    "SkillServicePort",
    "TelemetryConfigServicePort",
    "TelemetryPreferencesServicePort",
    "TelemetryServicePort",
    "WebOptionsServicePort",
    "WebRuntimeServicePort",
]


def build_agent_services(
    *,
    llm: "LLMProvider",
    registry: "ToolRegistryPort",
    tool_context: "ToolContext",
    policy: Optional["ApprovalPolicy"],
    bus: Optional["EventBus"],
    redactor: Optional["SecretRedactor"],
    hook_port: Optional["HookPort"],
    user_input_port: Optional["UserInputPort"],
    system_prompt: str,
    context_manager: Optional["ContextManager"],
    context_assembler: Optional["ContextAssembler"],
    prompt_assembler: Optional["PromptAssembler"],
    working_context_store: Optional["WorkingContextStore"],
    tool_microcompactor: Optional["ToolMicrocompactor"],
    context_checkpoint_store: Optional["ContextCheckpointStore"],
    reminder_catalog: Optional["ReminderCatalog"],
    registry_provider: Callable[[], Optional["PromptFragmentRegistry"]],
    execution_runtime: Optional["ExecutionRuntimePort"] = None,
    control_plane: Optional["ControlPlanePort"] = None,
    knowledge: Optional["KnowledgeServicePort"] = None,
    artifact_store: Optional["ArtifactStorePort"] = None,
) -> AgentServices:
    """Build the stable service graph shared by all turn executors."""
    # A session-scoped file-version registry detects stale whole-file writes.
    # It is injected here (once per loop) rather than created inside tools, so
    # two sessions never share a registry and tools stay dependency-free.
    if tool_context.services.file_versions is None:
        tool_context = replace(
            tool_context,
            services=replace(
                tool_context.services,
                file_versions=InMemoryFileVersionRegistry(),
            ),
        )
    # Import concrete agent-layer implementations lazily to keep this helper out
    # of import cycles while retaining the same construction semantics as before.
    from krelcode.decision.agent.context.context_assembler import ContextAssembler
    from krelcode.decision.agent.context.context_source import RetrievedMemoryContextSource, default_context_sources
    from krelcode.decision.agent.context.tool_microcompact import ToolMicrocompactor
    from krelcode.decision.agent.context.working_context import WorkingContextStore
    from krelcode.decision.agent.context.working_context_source import WorkingContextSource
    from krelcode.decision.agent.prompt.prompt_assembler import PromptAssembler
    from krelcode.decision.agent.prompt.prompt_surface import PromptSurfaceRegistry, main_prompt_surface
    from krelcode.decision.agent.turn.assemble.reminders import default_reminder_catalog
    from krelcode.core.events import EventBus

    working_context = working_context_store or WorkingContextStore(
        tool_context.workspace_root,
        redactor=redactor.redact if redactor is not None else None,
    )
    if working_context.redactor is None and redactor is not None:
        working_context.redactor = redactor.redact
    if tool_microcompactor is not None and context_manager is not None:
        context_manager.microcompactor = tool_microcompactor
    if context_manager is not None:
        if context_manager.working_context_provider is None:
            context_manager.working_context_provider = (
                lambda: working_context.snapshot())
        if redactor is not None:
            context_manager.redactor = redactor
    microcompactor = (
        tool_microcompactor
        or (context_manager.microcompactor if context_manager is not None else None)
        or ToolMicrocompactor()
    )
    if context_assembler is None:
        effective_context_assembler = ContextAssembler(
            default_context_sources(
                working_context_store=working_context,
                knowledge_retriever=knowledge,
            ))
    else:
        effective_context_assembler = context_assembler
        if (
            working_context_store is not None
            and "working_context" not in effective_context_assembler.source_names
        ):
            effective_context_assembler.register(
                WorkingContextSource(working_context))
        if "memory_retrieval" not in effective_context_assembler.source_names:
            effective_context_assembler.register(RetrievedMemoryContextSource())
        if knowledge is not None and "knowledge" not in effective_context_assembler.source_names:
            from krelcode.decision.agent.context.knowledge_context_source import KnowledgeContextSource
            effective_context_assembler.register(KnowledgeContextSource(knowledge))
    effective_prompt_assembler = prompt_assembler or PromptAssembler(
        effective_context_assembler,
        registry_provider=registry_provider,
    )
    surface_registry: PromptSurfaceRegistry = PromptSurfaceRegistry({
        "main": (main_prompt_surface(system_prompt),),
    })
    resolved_execution_runtime = (
        execution_runtime
        or registry.execution_runtime()
    )
    return AgentServices(
        core=CoreRuntimeServices(
            llm=llm,
            registry=registry,
            control_plane=control_plane,
            execution_runtime=resolved_execution_runtime,
            tool_context=tool_context,
            bus=bus or EventBus(),
            policy=policy,
            redactor=redactor,
            hook_port=hook_port,
            user_input_port=user_input_port,
            artifact_store=artifact_store,
        ),
        context=ContextRuntimeServices(
            manager=context_manager,
            assembler=effective_context_assembler,
            working_context=working_context,
            tool_microcompactor=microcompactor,
            reminder_catalog=reminder_catalog or default_reminder_catalog(),
            checkpoint=context_checkpoint_store,
            knowledge=knowledge,
        ),
        prompt=PromptRuntimeServices(
            assembler=effective_prompt_assembler,
            surface_registry=surface_registry,
        ),
        extensions=ExtensionRuntimeServices(),
        session=SessionRuntimeServices(),
    )


__all__ = ["build_agent_services"]
