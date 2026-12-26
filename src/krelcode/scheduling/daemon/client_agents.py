"""Daemon-backed subagent manager and remote handle DTO."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, cast

from krelcode.core.redact import SecretRedactor
from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.delegation import DelegationContract, DelegationParentContext, DelegationRelation, DelegationResult, HandoffContract, WorkspaceVersion
from krelcode.contracts.remote_agent import RemoteTaskBinding
from krelcode.scheduling.subagent.feed import AgentFeedEntry, AgentFeedPage
from krelcode.scheduling.subagent.sidechain import SidechainStore, read_sidechain
from .client_transport import DaemonClient, DaemonUnavailable
from .protocol import DEFAULT_RPC_TIMEOUT, RPCError


@dataclass
class RemoteAgentHandle:
    id: str
    task: str
    status: str = "running"
    result: Optional[str] = None
    error: Optional[str] = None
    turns: int = 0
    queue: List[str] = field(default_factory=list)
    worktree: Optional[Path] = None
    branch: Optional[str] = None
    forked: bool = False
    definition: str = ""
    sidechain_path: Optional[Path] = None
    model: str = ""
    provider: str = ""
    permission_mode: str = ""
    mcp_servers: Tuple[str, ...] = field(default_factory=tuple)
    latest_sequence: int = 0
    application_request: Optional[ApplicationRequest] = None
    delegation_contract: Optional[DelegationContract] = None
    delegation_relation: Optional[DelegationRelation] = None
    handoff_contract: Optional[HandoffContract] = None
    delegation_result: Optional[DelegationResult] = None
    responsibility_owner: str = ""
    base_workspace_version: WorkspaceVersion = field(
        default_factory=WorkspaceVersion)
    result_workspace_version: WorkspaceVersion = field(
        default_factory=WorkspaceVersion)
    budget_usage: Dict[str, float] = field(default_factory=dict)
    reported_budget_usage: Dict[str, float] = field(default_factory=dict)
    retry_count: int = 0
    context_checkpoint_id: str = ""
    finished_at: float = 0.0
    local_task_id: str = ""
    remote_agent_id: str = ""
    remote_agent_version: str = "1"
    remote_protocol: str = "krelcode-daemon"
    remote_task_binding: Optional[RemoteTaskBinding] = None

    def preview(self) -> str:
        text = self.result or self.error or ""
        if len(text) > 160:
            text = text[:160] + "…"
        return text.replace("\n", " ")

    @property
    def remote_task_id(self) -> str:
        return self.id


class DaemonSubagentManager:
    """SubagentManager-compatible facade backed by the workspace daemon."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        config_path: Optional[Path] = None,
        client: Optional[DaemonClient] = None,
        redactor: Optional[SecretRedactor] = None,
        idle_timeout: Optional[float] = None,
        feed_max_entries: int = 2_000,
        feed_max_entry_chars: int = 24_000,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.client = client or DaemonClient(
            self.workspace_root, config_path=config_path, redactor=redactor)
        self._redactor = redactor
        self.client.redactor = redactor
        self.idle_timeout = idle_timeout
        self.feed_max_entries = feed_max_entries
        self.feed_max_entry_chars = feed_max_entry_chars
        self.sidechains = SidechainStore(self.workspace_root, redactor=redactor)
        # Compatibility attributes assigned by the composition root.  They do
        # not control the remote manager; model changes require a daemon restart
        # until an explicit remote reconfigure RPC is introduced.
        self.llm: Optional[object] = None
        self.prompt_profile = ""
        self.prompt_release_id = ""
        self.prompt_calibrations: Sequence[object] = ()
        self.hook_port = None
        self.get_parent_history = None
        self.cache_ledger_provider = None
        self._cache: Dict[str, RemoteAgentHandle] = {}

    @property
    def redactor(self) -> Optional[SecretRedactor]:
        return self._redactor

    @redactor.setter
    def redactor(self, value: Optional[SecretRedactor]) -> None:
        self._redactor = value
        self.client.redactor = value
        self.sidechains.redactor = value

    async def _request(
        self,
        operation: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        timeout: float = DEFAULT_RPC_TIMEOUT,
    ) -> Any:
        await self.client.ensure_started(idle_timeout=self.idle_timeout)
        return await self.client.request(
            f"agent.{operation}", params or {}, timeout=timeout)

    def _sync_list(self) -> List[Dict[str, Any]]:
        try:
            rows = self.client._request_sync("agent.list", {})
        except (DaemonUnavailable, RPCError):
            return []
        return [item for item in rows if isinstance(item, dict)]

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
        local_task_id: str = "",
    ) -> RemoteAgentHandle:
        data = await self._request("spawn", {
            "task": task,
            "isolated": isolated,
            "fork_context": fork_context,
            "definition": definition,
            "application": (
                application_request.to_dict()
                if application_request is not None else None
            ),
            "delegation_contract": (
                contract.to_dict() if contract is not None else None),
            "delegation_parent": (
                parent_context.to_dict()
                if parent_context is not None else None),
            "local_task_id": str(local_task_id or ""),
        }, timeout=60.0)
        handle = _remote_handle(data)
        self._cache[handle.id] = handle
        return handle

    async def send_input(
        self,
        agent_id: str,
        message: str,
        interrupt: bool = False,
        *,
        application_request: Optional[ApplicationRequest] = None,
    ) -> Tuple[RemoteAgentHandle, str]:
        data = await self._request("send_input", {
            "agent_id": agent_id,
            "message": message,
            "interrupt": bool(interrupt),
            "application": (
                application_request.to_dict()
                if application_request is not None else None
            ),
        })
        handle = _remote_handle(data.get("agent") or {})
        self._cache[handle.id] = handle
        return handle, str(data.get("action") or "")

    async def pause(self, agent_id: str) -> RemoteAgentHandle:
        return await self._control("pause", agent_id)

    async def resume(self, agent_id: str) -> RemoteAgentHandle:
        return await self._control("resume", agent_id)

    async def kill(self, agent_id: str) -> RemoteAgentHandle:
        return await self._control("kill", agent_id)

    async def retry(
        self,
        agent_id: str,
        *,
        definition: str = "",
    ) -> RemoteAgentHandle:
        data = await self._request("retry", {
            "agent_id": agent_id,
            "definition": definition,
        }, timeout=60.0)
        handle = _remote_handle(data.get("agent") or {})
        self._cache[handle.id] = handle
        return handle

    async def record_delegation_result(
        self,
        handle: RemoteAgentHandle,
        result: DelegationResult,
    ) -> None:
        handle.delegation_result = result
        await self._request("record_result", {
            "agent_id": handle.id,
            "result": result.to_dict(),
        }, timeout=20.0)

    async def _control(self, operation: str, agent_id: str) -> RemoteAgentHandle:
        data = await self._request(operation, {"agent_id": agent_id}, timeout=20.0)
        handle = _remote_handle(data.get("agent") or {})
        self._cache[handle.id] = handle
        return handle

    async def wait(
        self, agent_id: str, timeout: Optional[float] = None,
    ) -> RemoteAgentHandle:
        data = await self._request("wait", {
            "agent_id": agent_id,
            "timeout": 60.0 if timeout is None else float(timeout),
        }, timeout=(60.0 if timeout is None else float(timeout)) + 5.0)
        handle = _remote_handle(data)
        self._cache[handle.id] = handle
        return handle

    async def wait_many(
        self, agent_ids: List[str], timeout: Optional[float] = None,
    ) -> List[RemoteAgentHandle]:
        return [await self.wait(agent_id, timeout=timeout) for agent_id in agent_ids]

    def get(self, agent_id: str) -> Optional[RemoteAgentHandle]:
        if agent_id in self._cache:
            return self._cache[agent_id]
        for item in self._sync_list():
            if str(item.get("agent_id") or item.get("id")) == agent_id:
                return _remote_handle(item)
        return None

    @staticmethod
    def is_running(handle: RemoteAgentHandle) -> bool:
        return handle.status in {"running", "paused", "queued"}

    def feed(
        self, agent_id: str, after_sequence: int = 0, limit: int = 200,
    ) -> AgentFeedPage:
        try:
            data = self.client._request_sync("agent.feed", {
                "agent_id": agent_id,
                "after_sequence": max(0, int(after_sequence)),
                "limit": max(1, min(int(limit), 1_000)),
            }, timeout=10.0)
        except (DaemonUnavailable, RPCError) as exc:
            raise ValueError(str(exc)) from exc
        entries = tuple(
            AgentFeedEntry(
                agent_id=str(item.get("agent_id") or agent_id),
                sequence=int(item.get("sequence") or 0),
                kind=str(item.get("kind") or "event"),
                text=str(item.get("text") or ""),
                ts=float(item.get("ts") or 0.0),
                data=dict(item.get("data") or {}),
            )
            for item in data.get("entries", [])
            if isinstance(item, dict)
        )
        return AgentFeedPage(
            agent_id=str(data.get("agent_id") or agent_id),
            entries=entries,
            after_sequence=int(data.get("after_sequence") or after_sequence),
            latest_sequence=int(data.get("latest_sequence") or 0),
            dropped_through=int(data.get("dropped_through") or 0),
        )

    def status_lines(self) -> List[str]:
        lines: List[str] = []
        for record in self._sync_list():
            agent_id = str(record.get("agent_id") or record.get("id") or "")
            status = str(record.get("status") or "-")
            turns = int(record.get("turns") or 0)
            task = str(record.get("task") or "").replace("\n", " ")
            if len(task) > 60:
                task = task[:60] + "…"
            definition = (
                f" · 定义 {record.get('definition')}" if record.get("definition") else "")
            sequence = (
                f" · feed {record.get('latest_sequence')}"
                if record.get("latest_sequence") else "")
            line = (f"{agent_id} [{status}] {turns} 轮{definition}{sequence} · 任务: {task}")
            preview = record.get("result") or record.get("error")
            if preview and status in {"completed", "failed", "cancelled", "killed", "lost"}:
                line += f" · 结果: {str(preview)[:160].replace(chr(10), ' ')}"
            lines.append(line)
        return lines

    def active_ids(self) -> tuple[str, ...]:
        return tuple(sorted(
            str(record.get("agent_id") or record.get("id") or "")
            for record in self._sync_list()
            if str(record.get("status") or "") in {
                "running", "queued", "paused",
            }
            and (record.get("agent_id") or record.get("id"))
        ))

    def definition_lines(self) -> List[str]:
        try:
            data = self.client._request_sync("agent.definitions", {}, timeout=10.0)
            return [str(item) for item in data.get("lines", [])]
        except (DaemonUnavailable, RPCError):
            return []

    def sidechain_lines(self, limit: int = 50) -> List[str]:
        return [
            f"{info.agent_id} [{info.status or '-'}] run={info.run_id} "
            f"records={info.records} · {info.task[:60]} · {info.path}"
            for info in self.sidechains.list(limit=limit)
        ]

    def read_sidechain(self, value: str) -> Tuple[Path, Tuple[Dict[str, object], ...]]:
        path = self.sidechains.resolve(value)
        if path is None:
            raise ValueError(f"未找到 sidechain: {value}")
        return path, read_sidechain(path)

    def build_tools(self) -> List[object]:
        from krelcode.scheduling.subagent.tools import build_subagent_tools

        return cast(List[object], build_subagent_tools(self))

    async def shutdown(self) -> None:
        # Keep remote subagents alive when the REPL client exits.  They are
        # reclaimed by explicit kill, daemon stop, or daemon crash reconciliation.
        return None


def _remote_handle(raw: Dict[str, Any]) -> RemoteAgentHandle:
    agent_id = str(raw.get("agent_id") or raw.get("id") or "").strip()
    if not agent_id:
        raise ValueError("daemon 返回了无效 agent 信息")
    application = raw.get("application")
    contract_raw = raw.get("delegation_contract")
    relation_raw = raw.get("delegation_relation")
    handoff_raw = raw.get("handoff_contract")
    result_raw = raw.get("delegation_result")
    base_workspace = raw.get("base_workspace_version")
    result_workspace = raw.get("result_workspace_version")
    usage_raw = raw.get("budget_usage")
    local_task_id = str(raw.get("local_task_id") or "").strip()
    remote_agent_id = str(
        raw.get("remote_agent_id") or raw.get("definition") or agent_id).strip()
    remote_agent_version = str(
        raw.get("remote_agent_version") or "1").strip()
    remote_protocol = str(
        raw.get("remote_protocol") or "krelcode-daemon").strip()
    binding_raw = raw.get("remote_task_binding")
    remote_binding = (
        RemoteTaskBinding.from_mapping(binding_raw)
        if (
            isinstance(binding_raw, dict)
            and binding_raw.get("local_task_id")
            and binding_raw.get("remote_task_id")
            and binding_raw.get("agent_id")
        )
        else None
    )
    if remote_binding is None and local_task_id:
        remote_binding = RemoteTaskBinding(
            local_task_id=local_task_id,
            remote_task_id=agent_id,
            agent_id=remote_agent_id,
            protocol=remote_protocol,
            event_cursor=int(raw.get("latest_sequence") or 0),
        )
    return RemoteAgentHandle(
        id=agent_id,
        task=str(raw.get("task") or ""),
        local_task_id=local_task_id,
        remote_agent_id=remote_agent_id,
        remote_agent_version=remote_agent_version,
        remote_protocol=remote_protocol,
        remote_task_binding=remote_binding,
        status=str(raw.get("status") or "running"),
        result=(str(raw["result"]) if raw.get("result") is not None else None),
        error=(str(raw["error"]) if raw.get("error") is not None else None),
        turns=int(raw.get("turns") or 0),
        queue=[str(item) for item in raw.get("queue") or ()],
        worktree=(Path(str(raw["worktree"])) if raw.get("worktree") else None),
        branch=(str(raw.get("branch") or "") or None),
        forked=bool(raw.get("forked")),
        definition=str(raw.get("definition") or ""),
        sidechain_path=(
            Path(str(raw["sidechain_path"])) if raw.get("sidechain_path") else None),
        model=str(raw.get("model") or ""),
        provider=str(raw.get("provider") or ""),
        permission_mode=str(raw.get("permission_mode") or ""),
        mcp_servers=tuple(str(item) for item in raw.get("mcp_servers") or ()),
        latest_sequence=int(raw.get("latest_sequence") or 0),
        application_request=(
            ApplicationRequest.from_mapping(application)
            if isinstance(application, dict) else None
        ),
        delegation_contract=(
            DelegationContract.from_mapping(contract_raw)
            if isinstance(contract_raw, dict) else None
        ),
        delegation_relation=(
            DelegationRelation.from_mapping(relation_raw)
            if isinstance(relation_raw, dict) else None
        ),
        handoff_contract=HandoffContract.from_mapping(
            handoff_raw if isinstance(handoff_raw, dict) else None),
        delegation_result=(
            DelegationResult.from_mapping(result_raw)
            if isinstance(result_raw, dict) else None
        ),
        responsibility_owner=str(
            raw.get("responsibility_owner") or ""),
        base_workspace_version=WorkspaceVersion.from_mapping(
            base_workspace if isinstance(base_workspace, dict) else None),
        result_workspace_version=WorkspaceVersion.from_mapping(
            result_workspace if isinstance(result_workspace, dict) else None),
        budget_usage={
            str(key): float(value)
            for key, value in (
                usage_raw.items() if isinstance(usage_raw, dict) else ()
            )
        },
        reported_budget_usage={},
        retry_count=int(raw.get("retry_count") or 0),
        context_checkpoint_id=str(raw.get("context_checkpoint_id") or ""),
        finished_at=float(raw.get("finished_at") or 0.0),
    )



__all__ = ["DaemonSubagentManager", "RemoteAgentHandle"]
