"""子代理生命周期、交互式控制、实时 feed 与 sidechain 持久化。

每个子代理拥有独立 AgentLoop、history、ToolRegistry 和 child EventBus，共享
父级 provider、工作区与审批策略。Pause 是协作式的 step 边界暂停，Kill 才
取消 Task；Feed 使用稳定 sequence 供 UI/SDK 游标读取，sidechain 独立落盘。
"""

from krelcode.core.layout import WorkspaceLayout
from krelcode.contracts.orchestration_limiter import OrchestrationLimiterPort
import asyncio
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence

from krelcode.decision.agent.prompt.fragments import PromptFragment
from krelcode.decision.agent.turn.entry.loop import DEFAULT_MAX_STEPS
from krelcode.decision.agent.prompt.prompt_release import ModelProfileCalibration
from krelcode.decision.agent.prompts import PROMPT_PROFILE_AUTO
from krelcode.core.events import EventBus, SubagentSpawned
from krelcode.core.hooks import HookPort
from krelcode.core.messages import Message
from krelcode.core.redact import SecretRedactor
from krelcode.decision.llm.base import LLMProvider
from krelcode.contracts.approvals import ApprovalPolicy
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.contracts.tool import Tool, ToolContext
from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.artifact import ArtifactStorePort
from krelcode.contracts.delegation import DelegationContract, DelegationParentContext
from krelcode.contracts.delegation_verification import DelegationGrantStorePort
from .definition import AgentDefinitionManager
from .limits import AgentQuota
from .models import AgentHandle
from .manager_reads import MemoryStorePort, SubagentReadMixin
from .orchestration import SubagentOrchestrationMixin
from .manager_control import SubagentControlMixin
from .manager_spawn import SubagentSpawnMixin
from .sidechain import SidechainStore
from .worktrees import SubagentWorktreeManager

class SubagentManager(
    SubagentOrchestrationMixin,
    SubagentReadMixin,
    SubagentControlMixin,
    SubagentSpawnMixin,
):
    def __init__(
        self,
        llm: LLMProvider,
        tool_factory: Callable[[], List[Tool]],
        tool_context: ToolContext,
        policy: Optional[ApprovalPolicy] = None,
        bus: Optional[EventBus] = None,
        max_steps: int = DEFAULT_MAX_STEPS,
        context_budget: Optional[int] = None,
        redactor: Optional[SecretRedactor] = None,
        system_prompt_provider: Optional[Callable[[], str]] = None,
        hook_port: Optional[HookPort] = None,
        definitions: Optional[AgentDefinitionManager] = None,
        sidechain_store: Optional[SidechainStore] = None,
        feed_max_entries: int = 2_000,
        feed_max_entry_chars: int = 24_000,
        memory_store: Optional[MemoryStorePort] = None,
        llm_resolver: Optional[Callable[[str], LLMProvider]] = None,
        mcp_servers_provider: Optional[Callable[[], Iterable[str]]] = None,
        base_prompt_provider: Optional[Callable[[], str]] = None,
        base_prompt_for_llm: Optional[Callable[[LLMProvider], str]] = None,
        prompt_profile: str = PROMPT_PROFILE_AUTO,
        prompt_release_id: str = "",
        prompt_calibrations: Sequence[ModelProfileCalibration] = (),
        catalog_fragments_provider: Optional[
            Callable[[], Iterable[PromptFragment]]
        ] = None,
        cache_ledger_provider: Optional[Callable[[], object | None]] = None,
        artifact_store: Optional[ArtifactStorePort] = None,
        delegation_grants: Optional[DelegationGrantStorePort] = None,
        max_concurrent: int = 8,
        default_agent_quota: Optional[AgentQuota] = None,
        agent_quotas: Optional[Mapping[str, AgentQuota]] = None,
    ) -> None:
        self.llm = llm
        self.tool_factory = tool_factory
        self.tool_context = tool_context
        self.policy = policy or AllowAllPolicy()
        self.bus = bus or EventBus()
        self.max_steps = max_steps
        self.context_budget = context_budget
        self.redactor = redactor
        self.system_prompt_provider = system_prompt_provider
        self.base_prompt_provider = base_prompt_provider
        self.base_prompt_for_llm = base_prompt_for_llm
        self.prompt_profile = prompt_profile
        self.prompt_release_id = prompt_release_id
        self.prompt_calibrations = tuple(prompt_calibrations)
        self.catalog_fragments_provider = catalog_fragments_provider
        self.hook_port = hook_port
        self.definitions = definitions or AgentDefinitionManager(
            tool_context.workspace_root)
        self.sidechains = sidechain_store or SidechainStore(
            tool_context.workspace_root, redactor=redactor)
        if self.sidechains.redactor is None and redactor is not None:
            self.sidechains.redactor = redactor
        self.feed_max_entries = feed_max_entries
        self.feed_max_entry_chars = feed_max_entry_chars
        self.memory_store = memory_store
        self.llm_resolver = llm_resolver
        self.mcp_servers_provider = mcp_servers_provider
        self.artifact_store = artifact_store
        self.delegation_grants = (
            delegation_grants or _MemoryDelegationGrantStore())
        self.max_concurrent = max(1, int(max_concurrent))
        self._spawn_slots = asyncio.Semaphore(self.max_concurrent)
        self.default_agent_quota = default_agent_quota or AgentQuota()
        self.agent_quotas: dict[str, AgentQuota] = dict(agent_quotas or {})
        self._agent_semaphores: dict[str, asyncio.Semaphore] = {}
        self.orchestration_limiter: Optional[OrchestrationLimiterPort] = None  # None = 不限制
        self._handles: Dict[str, AgentHandle] = {}
        self._counter = 0
        self.worktrees = SubagentWorktreeManager(tool_context.workspace_root)
        self.get_parent_history: Optional[Callable[[], List[Message]]] = None
        self.cache_ledger_provider = cache_ledger_provider
        self.checkpoint_request: Optional[Callable[..., object]] = None
        self._closed = False

    # -- 生命周期 -----------------------------------------------------------------

    async def spawn(
        self,
        task: str,
        isolated: Optional[bool] = None,
        fork_context: Optional[bool] = None,
        *,
        definition: Optional[str] = None,
        application_request: Optional[ApplicationRequest] = None,
        contract: Optional[DelegationContract] = None,
        parent_context: Optional[DelegationParentContext] = None,
        origin_task_id: str = "",
        inline: bool = False,
    ) -> AgentHandle:
        """创建并启动后台子代理。

        definition 省略时使用内置 general-purpose；显式名称可指向内置或用户
        定义文件。未传 isolated/fork_context 时使用定义中的默认值。Definition
        的 permission/tool/MCP scope 只能相对父级收窄，审批与 Sandbox 继续
        继承父级。
        """
        if self._closed:
            raise RuntimeError("SubagentManager 已关闭")
        preparation = await self._prepare_spawn(
            task,
            isolated,
            fork_context,
            definition,
            application_request,
            contract,
            parent_context,
            origin_task_id,
        )
        self._counter += 1
        agent_id = f"a{self._counter}"
        scope = await self._prepare_spawn_scope(
            task,
            preparation,
            agent_id,
        )
        authorization = await self._authorize_spawn_scope(
            preparation,
            scope,
            agent_id,
        )
        handle, effective_task = await self._build_spawn_handle(
            task,
            preparation,
            scope,
            authorization,
            agent_id,
        )
        handle.inline = bool(inline)
        await self._acquire_slots(handle)
        try:
            await self._start_subagent(handle, effective_task)
        except Exception:
            self._release_slots(handle)
            raise
        await self.bus.emit(SubagentSpawned(
            agent_id,
            task,
            definition=handle.definition,
            delegation_id=scope.effective_contract.delegation_id,
            parent_task_id=preparation.parent_context.parent_task_id,
            parent_turn_id=preparation.parent_context.parent_turn_id,
            parent_session_id=preparation.parent_context.parent_session_id,
            parent_tool_call_id=str(
                preparation.parent_context.metadata.get("tool_call_id") or ""),
            relation_kind=authorization.relation_kind.value,
            responsibility_owner=authorization.responsibility_owner,
            contract_hash=scope.effective_contract.contract_hash,
            resumable=False,
        ))
        return handle

    # -- child feed ---------------------------------------------------------------

    async def shutdown(self) -> None:
        """取消所有运行/暂停子代理，存档 worktree 并关闭 sidechain。"""
        if self._closed:
            return
        self._closed = True
        active = [h for h in self._handles.values() if self.is_running(h)]
        active_tasks: List[asyncio.Task[None]] = []
        for handle in active:
            task = handle.task_obj
            if task is None:
                continue
            task.cancel()
            active_tasks.append(task)
        if active_tasks:
            await self._bounded_shutdown(active, active_tasks)
        for handle in self._handles.values():
            if handle.worktree is not None:
                await self.worktrees.finalize(handle)
                await self.worktrees.remove(handle)
            if handle.sidechain is not None:
                handle.sidechain.append_state(
                    handle.status, reason="manager_shutdown",
                    turns=handle.turns, result=handle.result, error=handle.error)
                handle.sidechain.append_history(
                    handle.loop.history, turn=handle.turns)
                handle.sidechain.close()

    # -- 工具池 -------------------------------------------------------------------

    def build_tools(self) -> List[Tool]:
        from .tools import build_subagent_tools
        return build_subagent_tools(self)


# re-exported from .memory_grants (public surface preserved)
from .memory_grants import (
    _MemoryDelegationGrantStore as _MemoryDelegationGrantStore,
)


def _layout(root: Path) -> WorkspaceLayout:
    return WorkspaceLayout.for_workspace(root)
