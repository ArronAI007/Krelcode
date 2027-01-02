"""Stable subagent runtime models and role prompt."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Mapping, Optional, Tuple

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.prompts import PROMPT_PROFILE_AUTO, build_system_prompt
from krelcode.contracts.delegation import DelegationContract, DelegationRelation, DelegationResult, HandoffContract, WorkspaceVersion
from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.agent import AgentContract
from .control import AgentControl
from .contracts import STATUS_RUNNING
from .feed import AgentFeed
from .sidechain import AgentSidechainWriter

SUBAGENT_ROLE_PROMPT = """\
You are a Krelcode SUBAGENT working on a delegated subtask.
- Focus strictly on the task you were given; do not ask the user questions.
- Use tools to do the work and verify results when possible.
- Your final text message is the report handed back to the parent agent: make it
  dense and self-contained (what was done, key results, file paths, caveats)."""


def build_subagent_system_prompt(
    *,
    profile: str = PROMPT_PROFILE_AUTO,
    provider: object = "",
    model: object = "",
) -> str:
    return build_system_prompt(
        SUBAGENT_ROLE_PROMPT,
        profile=profile,
        provider=provider,
        model=model,
    )


SUBAGENT_SYSTEM_PROMPT = build_subagent_system_prompt()

PREVIEW_CHARS = 160

INTERRUPT_MARKER = "\n[被打断，用户新指示] "


# 子代理是"尽力而为"的执行单元：它不注册 RuntimeTask（没有排队槽位、租约、检查点、
# 事件游标），因此**不参与任务恢复**——进程崩溃后只能从 sidechain
# （`.krelcode/sidechain/<run>/<agent>.jsonl`）人工回看，不能 resume。
# 需要可恢复的多单元编排请用 workflow（它们通过 runtime.submit 走持久化任务）。
SUBAGENT_DURABILITY = "best_effort"


@dataclass
class AgentHandle:
    id: str
    task: str
    loop: AgentLoop
    origin_task_id: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    status: str = STATUS_RUNNING
    result: Optional[str] = None
    error: Optional[str] = None
    turns: int = 0
    queue: List[str] = field(default_factory=list)
    queued_application_requests: List[Optional[ApplicationRequest]] = field(
        default_factory=list, repr=False)
    task_obj: Optional[asyncio.Task[None]] = field(default=None, repr=False)
    worktree: Optional[Path] = None
    branch: Optional[str] = None
    forked: bool = False
    definition: str = ""
    # 显式承载上面的声明，便于 UI/审计直接读取而不必知道常量
    resumable: bool = False
    feed: Optional[AgentFeed] = field(default=None, repr=False)
    control: AgentControl = field(default_factory=AgentControl, repr=False)
    sidechain_path: Optional[Path] = None
    sidechain: Optional[AgentSidechainWriter] = field(default=None, repr=False)
    context_checkpoint_id: str = ""
    inherited_memory_ids: Tuple[str, ...] = field(default_factory=tuple)
    instruction_layers: Tuple[str, ...] = field(default_factory=tuple)
    model: str = ""
    provider: str = ""
    prompt_profile: str = ""
    permission_mode: str = ""
    mcp_servers: Tuple[str, ...] = field(default_factory=tuple)
    kill_requested: bool = field(default=False, repr=False)
    cache_ledger_hash: str = ""
    application_request: Optional[ApplicationRequest] = None
    agent_contract: Optional[AgentContract] = None
    global_slot_acquired: bool = False
    orchestration_slot_acquired: bool = False
    agent_slot_acquired: bool = False
    #: 是否经运行时编排（False = 回落裸任务路径，SDK/单测场景）
    orchestrated: bool = False
    #: 工作流并行节点：直接在当前进程起子代理循环，不再提交子 runtime task
    inline: bool = False
    #: 运行时任务 id（与 id 相同；空 = 未进编排）
    runtime_task_id: str = ""
    delegation_contract: Optional[DelegationContract] = None
    delegation_relation: Optional[DelegationRelation] = None
    handoff_contract: Optional[HandoffContract] = None
    responsibility_owner: str = ""
    base_workspace_version: WorkspaceVersion = field(
        default_factory=WorkspaceVersion)
    result_workspace_version: WorkspaceVersion = field(
        default_factory=WorkspaceVersion)
    delegation_result: Optional[DelegationResult] = None
    retry_count: int = 0
    budget_usage: Mapping[str, float] = field(default_factory=dict)
    reported_budget_usage: Mapping[str, float] = field(default_factory=dict)
    last_input_message_id: str = ""
    last_input_status: str = ""
    last_input_ack_at: float = 0.0

    def preview(self) -> str:
        text = self.result or self.error or ""
        if len(text) > PREVIEW_CHARS:
            text = text[:PREVIEW_CHARS] + "…"
        return text.replace("\n", " ")


__all__ = [
    "AgentHandle",
    "INTERRUPT_MARKER",
    "PREVIEW_CHARS",
    "SUBAGENT_ROLE_PROMPT",
    "SUBAGENT_SYSTEM_PROMPT",
    "build_subagent_system_prompt",
]
