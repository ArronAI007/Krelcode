"""状态行渲染与刷新（从 presenter 拆出，控制单文件体积）。

拆出原因：``terminal_presenter.py`` 已超过 800 行上限；这段只做"把会话状态
投影成一行状态文本 + 按 150ms 节流刷新"，与呈现状态机无关。

宿主（``TerminalPresenter``）必须提供：``controller``、``loop``、``runner``、
``prompt``、``status_renderer``、``status_cwd``、``status_branch``、
``status_cache``、``last_status_draw``、``quick_status``、``tui_mouse``、
``review_pager``、``memory_cache``、``memory_pending_candidates``、
``session_path``、``state``、``input_ready``、``renderer``、
``refresh_panels()``、``styled_prompt()``、``prompt_text``。
"""

from __future__ import annotations

import pathlib
import shutil
import time
from typing import TYPE_CHECKING, Any, Optional

from krelcode.core.tokens import estimate_history_tokens
from krelcode.state.session.controller import SessionController
from .status_line import StatusLineRenderer, format_reasoning

if TYPE_CHECKING:
    from krelcode.state.session.state import SessionViewState
    from .prompt_writer import PromptWriter
    from .render import StreamRenderer

__all__ = ["StatusPresenterMixin", "compact_token_count"]


def compact_token_count(value: object) -> str:
    """``1234`` → ``1.2k``；非数字（缺失/None）显示 ``?``。"""
    if not isinstance(value, (int, float, str)):
        return "?"
    try:
        number = max(0, int(value))
    except (TypeError, ValueError):
        return "?"
    if number >= 1_000_000:
        return f"{number / 1_000_000:.1f}m".rstrip("0").rstrip(".")
    if number >= 1_000:
        return f"{number / 1_000:.1f}k".rstrip("0").rstrip(".")
    return str(number)


class StatusPresenterMixin:
    """状态行：组装文本、按宽度右对齐、节流刷新。"""

    controller: Optional["SessionController"]
    # 宿主暴露的服务聚合体；状态行只读其中几个字段（services/core/context）
    loop: Any
    runner: Any
    review_pager: Any
    memory_cache: Any
    prompt: "PromptWriter"
    renderer: "StreamRenderer"
    status_renderer: StatusLineRenderer
    status_cwd: str
    status_branch: str
    status_cache: str
    last_status_draw: float
    quick_status: str
    tui_mouse: bool
    memory_pending_candidates: int
    session_path: Optional[str]
    state: Optional["SessionViewState"]
    input_ready: Any

    def refresh_panels(self, *, queue_size: int = 0) -> None:  # 宿主实现
        raise NotImplementedError

    def styled_prompt(self, idle: bool) -> str:  # 宿主实现
        raise NotImplementedError

    @property
    def prompt_text(self) -> str:  # 宿主实现
        raise NotImplementedError

    def render_status(self, view: SessionViewState) -> str:
        """Build a status line without touching disk on every redraw."""
        if self.controller is None:
            return ""
        progress = view.status_text()
        if self.quick_status and not progress:
            progress = self.quick_status
        if self.tui_mouse:
            progress = (
                f"{progress} · Shift+拖拽复制"
                if progress else "Shift+拖拽复制"
            )
        if self.review_pager is not None and self.review_pager.active:
            mode = "待审批" if self.review_pager.can_decide else "只读"
            progress = (
                f"diff {mode} · {self.review_pager.review.stats} · "
                "j/k 滚动 · y/n 决定 · q 返回")
        elif not progress and self.controller.plan_manager.pending:
            progress = "计划待确认 · /plan approve 执行"
        tokens = estimate_history_tokens(self.loop.history)
        manager = self.loop.services.context.manager
        budget = getattr(manager, "max_tokens", None)
        token_text = compact_token_count(tokens)
        context = (
            f"ctx {token_text}/{compact_token_count(budget)}"
            if budget else f"ctx {token_text}"
        )
        memory_cache = self.memory_cache
        memory_total = memory_cache.total_entries if memory_cache else 0
        context += f" · mem {memory_total}"
        if self.memory_pending_candidates:
            context += f"+{self.memory_pending_candidates}"
        if self.runner is not None and self.runner.queue:
            progress = (
                f"{progress} · 队列 {len(self.runner.queue)}"
                if progress else f"队列 {len(self.runner.queue)}"
            )
        llm = self.loop.services.core.llm
        provider, model = (str(getattr(llm, key, "") or "")
                           for key in ("name", "model"))
        thinking = ""
        if getattr(
            getattr(llm, "capabilities", None), "supports_reasoning", False
        ):
            generation = getattr(llm, "generation", None)
            effort = ""
            if isinstance(generation, dict):
                effort = str(generation.get("reasoning_effort") or "")
            if not effort:
                effort = str(getattr(llm, "reasoning_effort", "") or "")
            thinking = format_reasoning(
                effort, getattr(llm, "thinking_budget", None))
        session = pathlib.Path(self.session_path).stem if self.session_path else ""
        return self.status_renderer.render(
            provider=provider, model=model, session=session,
            permission=f"权限 {self.controller.permission_manager.mode.value}",
            cwd=self.status_cwd, status=progress, tokens=str(tokens),
            context=context, branch=self.status_branch,
            thinking=thinking, two_space_prefix=True,
            width=self._status_width(),
        )

    def _status_width(self) -> int:
        """Terminal columns for right-aligning the model block."""
        try:
            return max(20, shutil.get_terminal_size((80, 24)).columns)
        except (OSError, ValueError):
            return 80

    def refresh_status(
        self,
        current: Optional[SessionViewState] = None,
        *,
        force: bool = False,
    ) -> None:
        if self.state is None or self.controller is None or self.runner is None:
            return
        self.refresh_panels(queue_size=len(self.runner.queue))
        now = time.monotonic()
        if not force and now - self.last_status_draw < 0.15:
            return
        view = current or self.state
        status = self.render_status(view)
        if status != self.status_cache:
            self.status_cache = status
            self.prompt.set_status(status)
        if view.is_running:
            self.prompt.retarget_prompt(
                self.styled_prompt(False), self.styled_prompt(True))
            # Stream output owns the cursor while tokens are arriving.  The
            # next status update after RunFinished restores the dock and input.
            if not self.renderer.output_active:
                self.prompt.resume_or_show(self.prompt_text)
        else:
            self.prompt.retarget_prompt(
                self.styled_prompt(True), self.styled_prompt(False))
        self.last_status_draw = now

    def restore_prompt(self) -> None:
        if self.state is None or self.runner is None:
            return
        self.refresh_panels(queue_size=len(self.runner.queue))
        self.status_cache = self.render_status(self.state)
        self.prompt.set_status(self.status_cache)
        if not self.state.is_running:
            # 输入框在流式输出期间被 suspend 时保留的草稿仍带运行态提示符；
            # 恢复前先换回空闲提示符，避免回答结束后残留 ↳ / 已提交草稿。
            self.prompt.retarget_prompt(
                self.styled_prompt(True), self.styled_prompt(False))
        self.prompt.resume_or_show(self.prompt_text)
        self.last_status_draw = time.monotonic()
        self.input_ready.set()
