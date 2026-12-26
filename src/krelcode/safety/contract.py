"""L5 mode, permission, tool and Sandbox contract.

The contract is provider-neutral, content-light and derived from the same
runtime snapshot, filtered tool pool, approval policy and Sandbox object that
enforce the request.  Prompt text never invents capabilities that the runtime
would reject.
"""

from __future__ import annotations

from ..contracts.runtime_task import PermissionMode
from ..contracts.security_modes import (
    DEFAULT_PERMISSION_MODES,
    PermissionModeTable,
)
from ..contracts.tool import ToolSource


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


def narrow_permission_mode(
    parent: PermissionMode | str,
    requested: PermissionMode | str,
    *,
    mode_table: PermissionModeTable = DEFAULT_PERMISSION_MODES,
) -> PermissionMode:
    """Return the least-permissive mode allowed by the parent boundary.

    严格度排名由权限模式表（``contracts/security_modes.py``）提供：PLAN 比
    READ_ONLY 更严，因为它额外带 plan 审批门。判定逻辑住在表里，本函数只做委托，
    避免再出现这里一套排名、企业策略另一套排名的分叉。
    """
    return mode_table.narrow(parent, requested)


__all__ = [
    "local_read_only_tool",
    "narrow_permission_mode",
]
