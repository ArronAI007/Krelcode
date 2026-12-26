"""git 自动提交（Aider 风格）：每轮结束时若工作区有变更则提交一次。

- AutoCommitter 是 EventBus 的异步订阅者：RunStarted 记 label，
  RunFinished 触发 commit_if_dirty()
- 提交信息: "krelcode: <用户输入预览>"
- 启动时把 .krelcode/ 追加进 .git/info/exclude（仅本地生效，
  不污染用户的 .gitignore；幂等）
- 失败安全：非 git 仓库 / git 不可用 / 无变更 / 提交失败，全部静默跳过
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from krelcode.core.events import RunFinished, RunStarted
from krelcode.core.events import AgentEvent
from krelcode.core.git import ensure_local_exclude, git_command as _git, git_is_repo

LABEL_MAX_CHARS = 60
EXCLUDE_ENTRY = ".krelcode/"


class AutoCommitter:
    def __init__(self, workspace_root: Path) -> None:
        self.root = Path(workspace_root).resolve()
        self._label = ""
        self.last_commit_output: Optional[str] = None

    async def on_event(self, event: AgentEvent) -> None:
        if isinstance(event, RunStarted):
            self._label = event.user_input.strip()[:LABEL_MAX_CHARS]
        elif isinstance(event, RunFinished):
            await self.commit_if_dirty()

    # -- 核心动作（也可单独调用/测试） --------------------------------------------------

    async def is_git_repo(self) -> bool:
        return await git_is_repo(self.root)

    async def commit_if_dirty(self) -> Optional[str]:
        """有未提交变更则 add -A + commit；返回 commit 输出（无操作返回 None）。"""
        if not await self.is_git_repo():
            return None
        status = await _git(self.root, "status", "--porcelain")
        if not status:
            return None
        await self.ensure_local_exclude()
        await _git(self.root, "add", "-A")
        message = f"krelcode: {self._label or 'auto-commit'}"
        out = await _git(self.root, "commit", "-m", message)
        self.last_commit_output = out
        return out

    async def ensure_local_exclude(self) -> bool:
        """把 .krelcode/ 写进 .git/info/exclude（幂等）；返回是否新增过。"""
        return await ensure_local_exclude(self.root, EXCLUDE_ENTRY)
