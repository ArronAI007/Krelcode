"""Persistent workspace daemon for background jobs and subagents.

导入约定：直接导入子模块（daemon.client / daemon.options / daemon.server …）。
包级 `__init__` 保持为空，避免 `from ...daemon.options import X` 顺手把
server/client/gateway 整棵子树拉进启动路径。"""

from __future__ import annotations

#: 不在这里 eager 导入整棵子树（那会把启动成本摊到每个入口）；
#: 调用方按需直接导入子模块，例如 'from krelcode.scheduling.daemon.options import ...'。

__all__: list[str] = []
