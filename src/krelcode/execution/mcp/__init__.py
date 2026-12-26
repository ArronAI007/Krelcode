"""MCP (Model Context Protocol) 客户端：stdio / SSE 双传输。

导入约定：直接导入子模块（mcp.supervisor / mcp.client / mcp.tools …）。
包级 `__init__` 保持为空，避免 supervisor 之外的东西（transport/server）在启动时被拉起。"""

from __future__ import annotations

#: 不在这里 eager 导入整棵子树（那会把启动成本摊到每个入口）；
#: 调用方按需直接导入子模块，例如 'from krelcode.execution.mcp.supervisor import ...'。

__all__: list[str] = []
