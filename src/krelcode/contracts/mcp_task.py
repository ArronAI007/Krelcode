"""Independent MCP Tasks-extension handle mapping."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping


class MCPTaskStatus(str, Enum):
    SUBMITTED = "submitted"
    WORKING = "working"
    INPUT_REQUIRED = "input_required"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"

    @property
    def terminal(self) -> bool:
        return self in {
            MCPTaskStatus.COMPLETED,
            MCPTaskStatus.FAILED,
            MCPTaskStatus.CANCELLED,
        }


@dataclass(frozen=True)
class MCPTaskHandle:
    server: str
    tool: str
    task_handle_id: str
    status: MCPTaskStatus | str = MCPTaskStatus.SUBMITTED
    protocol_version: str = ""
    mcp_session_id: str = ""
    tool_invocation_id: str = ""
    runtime_task_id: str = ""
    business_task_id: str = ""
    expires_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "server", "tool", "task_handle_id", "protocol_version",
            "mcp_session_id", "tool_invocation_id", "runtime_task_id",
            "business_task_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.server or not self.tool or not self.task_handle_id:
            raise ValueError("MCPTaskHandle 缺少 server/tool/handle")
        object.__setattr__(self, "status", MCPTaskStatus(self.status))
        if not self.business_task_id:
            object.__setattr__(
                self, "business_task_id", self.runtime_task_id)
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def task_handle_is_business_task(self) -> bool:
        """MCP task handles are protocol-scoped and never business identities."""
        return False

    def to_dict(self) -> dict[str, object]:
        return {
            "server": self.server,
            "tool": self.tool,
            "task_handle_id": self.task_handle_id,
            "status": MCPTaskStatus(self.status).value,
            "protocol_version": self.protocol_version,
            "mcp_session_id": self.mcp_session_id,
            "tool_invocation_id": self.tool_invocation_id,
            "runtime_task_id": self.runtime_task_id,
            "business_task_id": self.business_task_id,
            "expires_at": self.expires_at,
            "task_handle_is_business_task": False,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
        *,
        server: str,
        tool: str,
        protocol_version: str = "",
        mcp_session_id: str = "",
        tool_invocation_id: str = "",
        runtime_task_id: str = "",
        now: float | None = None,
    ) -> "MCPTaskHandle | None":
        handle_id = str(raw.get("taskId") or raw.get("task_id") or "")
        if not handle_id:
            return None
        raw_metadata = raw.get("metadata")
        status = str(raw.get("status") or "submitted")
        expires_at = float(str(raw.get("expiresAt") or 0.0))
        current = time.time() if now is None else float(now)
        if expires_at and expires_at <= current:
            status = MCPTaskStatus.FAILED.value
        try:
            resolved_status = MCPTaskStatus(status)
        except ValueError:
            resolved_status = MCPTaskStatus.UNKNOWN
        return cls(
            server=server,
            tool=tool,
            task_handle_id=handle_id,
            status=resolved_status,
            protocol_version=protocol_version,
            mcp_session_id=mcp_session_id,
            tool_invocation_id=tool_invocation_id,
            runtime_task_id=runtime_task_id,
            expires_at=expires_at,
            metadata={
                **(
                    dict(raw_metadata)
                    if isinstance(raw_metadata, Mapping) else {}),
                "mcp_task_handle": True,
            },
        )


__all__ = ["MCPTaskHandle", "MCPTaskStatus"]
