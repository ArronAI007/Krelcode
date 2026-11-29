"""Concrete resource inventory and verification for task recovery."""

from __future__ import annotations

from typing import Mapping, Optional, Protocol, Sequence, cast


class _ShellJobPort(Protocol):
    @property
    def job_id(self) -> str: ...

    @property
    def running(self) -> bool: ...


class _ShellJobsPort(Protocol):
    def list_jobs(self) -> Sequence[_ShellJobPort]: ...


class _SubagentHandlePort(Protocol):
    @property
    def status(self) -> object: ...


class _SubagentsPort(Protocol):
    def active_ids(self) -> tuple[str, ...]: ...

    def get(self, agent_id: str) -> Optional[_SubagentHandlePort]: ...


class _MCPSupervisorPort(Protocol):
    def status(self) -> Sequence[Mapping[str, object]]: ...


class _BrowserPort(Protocol):
    @property
    def session_ids(self) -> tuple[str, ...]: ...


class RuntimeResourceInventory:
    """Collect and verify jobs, subagents, MCP servers and browser sessions."""

    def __init__(
        self,
        *,
        shell_jobs: Optional[object] = None,
        subagents: Optional[object] = None,
        mcp: Optional[object] = None,
        browser: Optional[object] = None,
    ) -> None:
        self.shell_jobs = cast(Optional[_ShellJobsPort], shell_jobs)
        self.subagents = cast(Optional[_SubagentsPort], subagents)
        self.mcp = cast(Optional[_MCPSupervisorPort], mcp)
        self.browser = cast(Optional[_BrowserPort], browser)

    def active_ids(self) -> tuple[str, ...]:
        resources: list[str] = []
        if self.shell_jobs is not None:
            resources.extend(
                f"job:{job.job_id}"
                for job in self.shell_jobs.list_jobs()
                if job.running
            )
        if self.subagents is not None:
            resources.extend(
                f"subagent:{agent_id}"
                for agent_id in self.subagents.active_ids()
            )
        if self.mcp is not None:
            resources.extend(
                f"mcp:{item.get('name')}"
                for item in self.mcp.status()
                if item.get("alive") and item.get("name")
            )
        if self.browser is not None:
            resources.extend(
                f"browser:{session_id}"
                for session_id in self.browser.session_ids
            )
        return tuple(dict.fromkeys(resources))

    def verify(
        self,
        resources: Sequence[str],
    ) -> Mapping[str, object]:
        existing: list[str] = []
        missing: list[str] = []
        unknown: list[str] = []
        details: dict[str, object] = {}
        for resource in resources:
            available, detail = self._resolve(resource)
            details[resource] = detail
            if available is True:
                existing.append(resource)
            elif available is False:
                missing.append(resource)
            else:
                unknown.append(resource)
        return {
            "existing": existing,
            "missing": missing,
            "unknown": unknown,
            "details": details,
        }

    def _resolve(self, resource: str) -> tuple[Optional[bool], object]:
        kind, _, identifier = resource.removeprefix("wait:").partition(":")
        if not identifier:
            return None, {"reason": "resource identifier missing"}
        if kind in {"job", "shell", "shell-job"}:
            if self.shell_jobs is None:
                return None, {"reason": "shell job manager unavailable"}
            job = next(
                (
                    item for item in self.shell_jobs.list_jobs()
                    if item.job_id == identifier
                ),
                None,
            )
            return (
                job is not None,
                {"running": bool(job.running) if job is not None else False},
            )
        if kind == "subagent":
            if self.subagents is None:
                return None, {"reason": "subagent manager unavailable"}
            handle = self.subagents.get(identifier)
            return (
                handle is not None,
                {
                    "status": str(handle.status) if handle is not None else "",
                },
            )
        if kind == "mcp":
            if self.mcp is None:
                return None, {"reason": "MCP supervisor unavailable"}
            status = next(
                (
                    item for item in self.mcp.status()
                    if str(item.get("name") or "") == identifier
                ),
                None,
            )
            return (
                status is not None and bool(status.get("alive")),
                {"alive": bool(status and status.get("alive"))},
            )
        if kind == "browser":
            if self.browser is None:
                return None, {"reason": "browser runtime unavailable"}
            return (
                identifier in self.browser.session_ids,
                {"session_id": identifier},
            )
        return None, {"reason": f"unsupported resource kind: {kind}"}


__all__ = ["RuntimeResourceInventory"]
