"""Safe, bounded browser sessions for optional page automation.

导入约定：直接导入子模块（browser.runtime / browser.backend / browser.transfers）。
包级 `__init__` 保持为空：browser 是可选能力，不该在每次启动时导入它的整棵子树。"""

from __future__ import annotations

#: 不在这里 eager 导入整棵子树（那会把启动成本摊到每个入口）；
#: 调用方按需直接导入子模块，例如 'from krelcode.execution.browser.runtime import ...'。

__all__: list[str] = []
