"""Terminal presentation adapter for the conversation host.

The presenter owns visual state, prompt rendering, panels, status lines, and
review displays.  Conversation flow and session ownership remain in
``ConversationHost`` so terminal rendering can be replaced independently.
"""
from __future__ import annotations


import asyncio
import os
import pathlib
import shlex
import shutil
import sys
import threading
import time
from typing import Awaitable, Callable, Optional, cast

from ..agent.turn.entry.loop import AgentLoop
from ..core.tokens import estimate_history_tokens
from ..core.events import RunStarted
from krelcode.core.events import AgentEvent
from krelcode.core.context_events import MemoryCandidateObserved, MemoryWritten
from ..core.redact import SecretRedactor
from ..session.controller import SessionController
from ..session.input import InputAction, InputProcessor
from ..session.memory import MemoryStore
from ..session.memory_candidates import AutoMemoryCoordinator
from ..session.memory_models import MemoryStoreSnapshot
from ..session.repl_session import ReplSessionRunner
from ..session.state import SessionViewState
from ..contracts.approvals import ApprovalScope
from .approval import ApprovalRequest
from .alt_screen import AltScreenSurface
from .history_paths import prompt_history_path
from .presenter_mouse import TranscriptMouseMixin
from .tui.alt_screen_prompt import AltScreenPrompt
from .diff_review import (
    DiffPager,
    DiffReview,
    build_tool_call_review,
    collect_git_review,
)
from .editor import InputHistory
from .external_editor import open_external_editor
from .render import CYAN, RESET, StreamRenderer, auto_color
from .repl_primitives import (
    IDLE_PROMPT,
    RUNNING_PROMPT,
    PanelController,
    PromptWriter,
    TerminalLineEditor,
    _stdout_write,
)
from .repl_surface import match_slash_commands, print_banner
from .status_line import (
    StatusLineRenderer,
    format_cwd,
    format_reasoning,
    git_branch_state,
)
from .tui.mouse import MouseEvent
from .tui.command_overlays import build_command_overlay
from .tui.interactive import ApprovalOverlay, ChoiceOverlay
from .tui.overlay import DiffOverlay, OverlayStack
from .tui.overlay_actions import tree_overlay
from .tui.panels import build_panels


def _ui_debug(message: str) -> None:
    """Optional diagnostics: ``KRELCODE_UI_DEBUG=/tmp/krelcode-ui.log``."""
    path = os.environ.get("KRELCODE_UI_DEBUG")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{time.time():.3f} {message}\n")
    except OSError:
        # Diagnostics must never affect an interactive session.
        return


def _compact_token_count(value: object) -> str:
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


class TerminalPresenter(TranscriptMouseMixin):
    """Render one interactive conversation into a terminal."""

    def __init__(
        self,
        loop: AgentLoop,
        *,
        tool_names: Optional[list[str]] = None,
        session_path: Optional[str] = None,
        webui_url: Optional[str] = None,
        input_fn: Optional[Callable[[str], str | Awaitable[str]]] = None,
        redactor: Optional[SecretRedactor] = None,
        history_path: Optional[pathlib.Path] = None,
        persist_history: Optional[bool] = None,
        tui_mouse: bool = False,
        ui_mode: str = "native",
        ui_scrollbar: str = "auto",
        ui_exit_output: str = "transcript",
        show_thinking: bool = False,
    ) -> None:
        self.loop = loop
        self.tool_names = tool_names
        self.session_path = session_path
        self.webui_url = webui_url
        self.input_fn = input_fn
        self.redactor = redactor
        self.tui_mouse = tui_mouse
        self.workspace_root = loop.tool_context.workspace_root
        self.use_color = auto_color()
        requested_mode = str(ui_mode or "fullscreen").lower()
        self.ui_mode = requested_mode
        if self.ui_mode not in {"native", "fullscreen"}:
            raise ValueError(f"未知 UI 模式: {ui_mode}")
        if self.ui_mode == "fullscreen" and not sys.stdout.isatty():
            self.ui_mode = "native"
        _ui_debug(
            f"presenter requested={requested_mode} resolved={self.ui_mode} "
            f"stdin_tty={sys.stdin.isatty()} stdout_tty={sys.stdout.isatty()}")
        self.alt_screen: Optional[AltScreenSurface] = (
            AltScreenSurface(
                color=self.use_color,
                scrollbar=ui_scrollbar,
                exit_output=ui_exit_output,
                show_thinking=show_thinking,
            )
            if self.ui_mode == "fullscreen" else None
        )
        if self.alt_screen is not None and session_path:
            self.alt_screen.exit_hint = (
                f"会话已保存：krelcode --resume "
                f"{pathlib.Path(session_path).stem}")
        self.prompt: PromptWriter = (
            AltScreenPrompt(self.alt_screen, color=self.use_color)
            if self.alt_screen is not None
            else PromptWriter(color=self.use_color)
        )
        self._output_row_sequence = 0
        self._ephemeral_panels: tuple[str, ...] = ()  # 原生模式的命令输出
        self._tool_click_anchors: dict[int, int] = {}
        self._thinking_click_anchor: Optional[int] = None
        stream_start = self.alt_screen.begin_stream_reconcile if self.alt_screen else None
        stream_replace = self.alt_screen.replace_streamed_since if self.alt_screen else None
        self.renderer = StreamRenderer(
            write=(
                self.alt_screen.write_transcript
                if self.alt_screen is not None
                else self._prompt_write
            ),
            redactor=redactor,
            show_thinking=show_thinking,
            on_tool_line=(
                self.alt_screen.mark_tool
                if self.alt_screen is not None
                else self._register_tool_click_anchor
            ),
            on_thinking_line=(
                self.alt_screen.mark_thinking
                if self.alt_screen is not None
                else self._register_thinking_click_anchor
            ),
            on_thinking_delta=self.alt_screen.append_thinking_delta if self.alt_screen else None,
            on_stream_start=stream_start,
            on_stream_replace=stream_replace,
            tool_lines_clickable=(
                self.alt_screen is not None or self.tui_mouse),
        )
        if self.alt_screen is not None:
            self.renderer.set_thinking_expander(
                self.alt_screen.toggle_latest_thinking)
        self.input_ready = threading.Event()

        explicit_history_path = history_path is not None
        persistent_history = (
            (input_fn is None or explicit_history_path)
            if persist_history is None else persist_history
        )
        if history_path is None:
            # 输入历史按会话隔离：↑/↓ 只翻阅当前对话
            history_path = prompt_history_path(session_path)
        self.input_history = InputHistory(
            path=history_path if persistent_history else None,
            redact=redactor.redact if redactor is not None else None,
        )

        self.controller: Optional[SessionController] = None
        self.state: Optional[SessionViewState] = None
        self.runner: Optional[ReplSessionRunner] = None
        self.processor: Optional[InputProcessor] = None
        self.editor: Optional[TerminalLineEditor] = None
        self.panel_controller = PanelController()
        self.quick_status = ""
        self.review_pager: Optional[DiffPager] = None
        self.model_switch: Optional[Callable[[Optional[str]], str]] = None
        self.model_discovery_task: Optional[asyncio.Task[None]] = None
        self.overlays = OverlayStack()
        self.approval_review: Optional[DiffReview] = None
        self.git_review: Optional[DiffReview] = None
        self.memory_cache: Optional[MemoryStoreSnapshot] = None
        self.memory_pending_candidates = 0
        self.memory_mode = ""
        self.status_cache = ""
        self.last_status_draw = 0.0
        configured_status_renderer = (
            loop.services.extensions.status_line_renderer)
        self.status_renderer: StatusLineRenderer = (
            configured_status_renderer
            if isinstance(configured_status_renderer, StatusLineRenderer)
            else StatusLineRenderer())
        self.status_branch, git_state = git_branch_state(self.workspace_root)
        # 形状始终是 目录(分支)：没有分支时说明原因，而不是留空
        branch_placeholder = "" if self.status_branch else (
            "detached" if git_state == "detached" else "无仓库")
        self.status_cwd = format_cwd(
            self.workspace_root,
            branch=self.status_branch,
            branch_placeholder=branch_placeholder,
        )

    def _emit(self, text: str, *, header: bool = False) -> None:
        """The single output path for non-streamed lines.

        In fullscreen mode the viewport owns the screen: writing straight to
        stdout leaves artifacts behind the alt screen (the banner used to be
        printed twice-spaced and scrollable-by-nobody). Everything that is not
        streamed must go through the surface transcript instead.
        """
        if self.alt_screen is not None:
            self.alt_screen.write_transcript(text, header=header)
            return
        _stdout_write(text)

    def _prompt_write(self, text: str) -> None:
        # Preserve the current draft while an asynchronous event writes output.
        self.prompt.suspend()
        self._emit(text)
        self._output_row_sequence += text.count("\n")

    @property
    def prompt_text(self) -> str:
        return self.styled_prompt(self.state.is_running if self.state else False)

    def styled_prompt(self, running: bool) -> str:
        text = RUNNING_PROMPT if running else IDLE_PROMPT
        return f"{CYAN}{text}{RESET}" if self.use_color else text

    def bind(
        self,
        controller: SessionController,
        state: SessionViewState,
        runner: ReplSessionRunner,
        processor: InputProcessor,
        memory_store: MemoryStore,
    ) -> None:
        self.controller = controller
        self.state = state
        self.runner = runner
        self.processor = processor
        self.refresh_memory_cache()
        self.editor = TerminalLineEditor(
            self.prompt,
            self.suggest,
            color=self.use_color,
            history=self.input_history,
            panels=self.panel_controller,
            on_diff_pager_change=lambda: self.refresh_panels(
                queue_size=len(runner.queue)),
            mouse_reporting=(
                self.alt_screen is not None or self.tui_mouse),
            on_mouse_click=self.handle_transcript_mouse,
            on_overlay_key=self._handle_overlay_key,
            on_viewport_key=(
                self.alt_screen.handle_viewport_key
                if self.alt_screen is not None else None),
            viewport_search_active=self._viewport_search_active,
            on_copy=(
                self.alt_screen.copy_selection
                if self.alt_screen is not None else None
            ),
            on_external_editor=self._open_external_editor,
        )
    def _viewport_search_active(self) -> bool:
        surface = self.alt_screen
        return bool(surface is not None and surface.search_active)

    def _open_external_editor(self, text: str) -> Optional[str]:
        return open_external_editor(
            text, prompt=self.prompt, emit=self._emit)
    def show_command_overlay(self, command: str, result: object) -> bool:
        """Render command output as a modal overlay in fullscreen mode."""
        if self.alt_screen is None:
            return False
        current = (
            f"{getattr(self.loop.llm, 'name', '')}/"
            f"{getattr(self.loop.llm, 'model', '')}")
        overlay = build_command_overlay(
            command, result,
            model_switch=self.model_switch,
            current_model=current,
            controller=self.controller,
            emit=self._emit,
            refresh=lambda: self.refresh_panels(
                queue_size=len(self.runner.queue) if self.runner else 0),
            render_overlay=self._render_overlay,
            task_slot=self,
        )
        if overlay is None:
            return False
        self.overlays.push(overlay)
        on_open = getattr(overlay, "on_open", None)
        if callable(on_open):
            on_open()
        self._render_overlay()
        return True

    def _render_overlay(self) -> None:
        if not self.overlays.active:
            return
        terminal = shutil.get_terminal_size((80, 24))
        lines = self.overlays.render(
            max(1, terminal.columns - 1),
            max(8, terminal.lines - 8),
            color=self.use_color,
        )
        self.prompt.set_panels(lines)
        self.prompt.resume_or_show(self.prompt_text)
    def _handle_overlay_key(self, key: str) -> bool:
        if not self.overlays.active:
            return False
        if isinstance(self.overlays.top, DiffOverlay):
            return False
        top = self.overlays.top
        result = self.overlays.handle_key(key)
        if (
            result.startswith("select:")
            and isinstance(top, ChoiceOverlay) and top.id == "model"
            and self.model_switch is not None
        ):
            choice = top.options[int(result.split(":", 1)[1])]
            self._emit(f"  [model] {self.model_switch(choice)}\n")
            self.overlays.remove("model")
        if result in {"approve", "reject", "always"}:
            self.overlays.remove("approval")
            if self.runner is not None:
                self.runner.resolve_approval(
                    {"approve": "y", "reject": "n", "always": "a"}[result])
        if not self.overlays.active:
            self.prompt.set_panels(())
            self.refresh_panels(
                queue_size=len(self.runner.queue) if self.runner else 0)
            self.prompt.resume_or_show(self.prompt_text)
        else:
            self._render_overlay()
        return True
    def _register_tool_click_anchor(self, index: int) -> None:
        self._tool_click_anchors[index] = self._output_row_sequence
    def _register_thinking_click_anchor(self) -> None:
        self._thinking_click_anchor = self._output_row_sequence
    def start_alt_screen(self) -> None:
        _ui_debug(
            f"start_alt_screen resolved={self.ui_mode} "
            f"alt={self.alt_screen is not None}")
        if self.alt_screen is None:
            return
        self.alt_screen.set_click_handler(self._handle_alt_click)
        self.alt_screen.start()
        _ui_debug(f"alt_active={self.alt_screen.active}")

    def stop_alt_screen(self) -> None:
        if self.alt_screen is not None:
            self.alt_screen.stop()

    def _handle_alt_click(self, kind: str, value: str) -> bool:
        if kind == "thinking":
            try:
                row = int(value)
            except ValueError:
                return False
            return self.alt_screen.toggle_thinking(row) if self.alt_screen else False
        if kind == "tool":
            return self.renderer.expand_tool_output(value)
        return False

    def show_banner(self) -> None:
        # print_banner 的 write 是"打印一行"语义（print 会补换行），
        # 而 _emit 原样写入，所以在边界处补换行。
        print_banner(
            self.loop,
            self.tool_names,
            session_path=self.session_path,
            webui_url=self.webui_url,
            write=lambda line: self._emit(f"{line}\n", header=True),
        )
        if self.alt_screen is not None:
            self.alt_screen.render(force=True)

    def suggest(self, text: str) -> list[tuple[str, str]]:
        if self.state is None or self.processor is None:
            return []
        return match_slash_commands(
            text,
            running=self.state.is_running,
            registry=self.processor.command_registry,
        )

    def refresh_memory_cache(self) -> None:
        memory_store = self.loop.services.session.memory
        if memory_store is not None:
            concrete_memory = cast(MemoryStore, memory_store)
            self.memory_cache = concrete_memory.dashboard_snapshot(limit=8)
        auto_memory = cast(
            Optional[AutoMemoryCoordinator],
            self.loop.services.extensions.auto_memory,
        )
        if auto_memory is None:
            self.memory_pending_candidates = 0
            self.memory_mode = ""
        else:
            self.memory_pending_candidates = auto_memory.queue.pending_count()
            self.memory_mode = auto_memory.mode.value

    COMMAND_PANEL_MAX_ROWS = 12

    def show_command_output(self, lines: tuple[str, ...]) -> bool:
        """原生模式：命令输出只在输入区上方**临时显示**（不写聊天记录）。"""
        if self.alt_screen is not None or not lines:
            return False
        # 非交互终端（管道/headless）没有面板可画：交给调用方 print
        if not getattr(self.prompt, "enabled", False):
            return False
        shown = list(lines[:self.COMMAND_PANEL_MAX_ROWS])
        if len(lines) > self.COMMAND_PANEL_MAX_ROWS:
            extra = len(lines) - self.COMMAND_PANEL_MAX_ROWS
            shown.append(f"…（另有 {extra} 行未展开）")
        self._ephemeral_panels = tuple(shown)
        self.prompt.set_panels(self._ephemeral_panels)
        return True

    def _clear_command_output(self) -> None:
        if self._ephemeral_panels:
            self._ephemeral_panels = ()
            self.refresh_panels()

    def refresh_panels(self, *, queue_size: int = 0) -> None:
        if (self.state is None or self.processor is None
                or self.controller is None or self.runner is None):
            return
        snapshot = self.loop.runtime_state.prompt.prompt_snapshot
        fragments = getattr(snapshot, "fragments", ())
        cache = getattr(snapshot, "cache", None)
        context_manager = self.loop.services.context.manager
        terminal = shutil.get_terminal_size((80, 24))
        columns = max(1, terminal.columns - 1)
        if self.overlays.active:
            overlay = self.overlays.render(
                columns, max(8, terminal.lines - 8), color=self.use_color)
            self.panel_controller.set_dock_visible(True)
            self.prompt.set_panels(overlay)
            return
        memory_cache = self.memory_cache
        panels = build_panels(
            self.state,
            permission_mode=self.controller.permission_manager.mode.value,
            queue_size=queue_size,
            context_tokens=estimate_history_tokens(self.loop.history),
            context_budget=getattr(context_manager, "max_tokens", None),
            fragment_count=len(fragments),
            stable_fragments=len(getattr(cache, "stable_fragments", ())),
            memory_entries=memory_cache.entries if memory_cache else (),
            memory_total=(
                memory_cache.total_entries if memory_cache is not None else 0),
            memory_tokens=memory_cache.tokens if memory_cache else 0,
            memory_pending=self.memory_pending_candidates,
            memory_mode=self.memory_mode,
            quick_status=self.quick_status,
            diff_review=self.approval_review or self.git_review,
        )
        self.panel_controller.set_panels(panels)
        layout = self.panel_controller.render(columns)
        dock_visible = (
            self.panel_controller.focused
            or (self.review_pager is not None and self.review_pager.active)
        )
        self.panel_controller.set_dock_visible(dock_visible)
        self.prompt.set_panels(layout.lines if dock_visible else ())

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
        token_text = _compact_token_count(tokens)
        context = (
            f"ctx {token_text}/{_compact_token_count(budget)}"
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
        self.prompt.resume_or_show(self.prompt_text)
        self.last_status_draw = time.monotonic()
        self.input_ready.set()

    def notice(self, message: str) -> None:
        self.prompt.suspend()
        self._emit(f"  {message}\n")
        if self.state is not None and self.state.is_running:
            self.refresh_status(self.state, force=True)

    def redact(self, value: object) -> str:
        text = str(value)
        return self.redactor.redact(text) if self.redactor is not None else text

    def show_attachment_notes(self, action: InputAction) -> None:
        for note_text in action.notes:
            self._emit(f"  [@] {note_text}")

    def mark_submitted(self) -> None:
        self._clear_command_output()
        if self.state is not None:
            self.prompt.submitted(raw=self.state.raw_input)

    def hide(self) -> None:
        self.prompt.hide()

    def finish(self) -> None:
        self.prompt.finish()
        self.prompt.clear_current_line()
    def on_session_event(self, event: AgentEvent) -> None:
        self.renderer(event)
        if isinstance(event, RunStarted):
            self._thinking_click_anchor = None
            if self.alt_screen is not None:
                self.alt_screen.begin_thinking_turn()
        if isinstance(event, (MemoryCandidateObserved, MemoryWritten)):
            self.refresh_memory_cache()
            refresh = getattr(self, "refresh_status", None)
            if refresh is not None:
                refresh(self.state)

    def end_stream(self) -> None:
        self.renderer.end_stream()
        # 流结束时把被帧节流吞掉的最后一帧画出来（否则文本停在半行）
        if self.alt_screen is not None:
            self.alt_screen.flush()

    def clear_review(self) -> None:
        if self.review_pager is not None:
            self.review_pager.active = False
        self.review_pager = None
        self.overlays.remove("diff")
        self.approval_review = None
        if self.editor is not None:
            self.editor.set_diff_pager(None)

    def activate_review(self, review: DiffReview, *, can_decide: bool) -> DiffPager:
        pager = DiffPager(review, can_decide=can_decide, active=True)
        self.review_pager = pager
        self.overlays.remove("diff")
        self.overlays.push(DiffOverlay(pager))
        if self.editor is not None:
            self.editor.set_diff_pager(pager)
        if self.runner is None:
            return pager
        self.refresh_panels(queue_size=len(self.runner.queue))
        return pager

    def show_approval(self, request: ApprovalRequest) -> None:
        tool_call = request.tool_call
        command = tool_call.arguments.get("command")
        detail = command if command is not None else tool_call.arguments
        self.prompt.suspend()
        self._emit(f"  [审批] {tool_call.name}: {self.redact(detail)}\n")
        self._emit(f"  原因: {self.redact(request.reason)}\n")
        if request.action_request is not None:
            approval = request.action_request
            preview = approval.preview
            self._emit(
                "  范围: "
                f"{ApprovalScope(approval.requested_scope).value} · "
                f"风险: {approval.risk} · "
                f"副作用: {approval.side_effect} · "
                f"可逆性: {approval.reversibility}\n")
            self._emit(
                f"  目标: {self.redact(preview.resource)}\n")
            if preview.target_versions:
                versions = ", ".join(
                    f"{self.redact(key)}={value[:12]}"
                    for key, value in preview.target_versions.items())
                self._emit(f"  对象版本: {versions}\n")
            self._emit(
                "  批准仅绑定当前参数、目标版本和 Environment；"
                "批准后发生变化将重新校验。\n")

        review = build_tool_call_review(
            tool_call, self.workspace_root, redactor=self.redactor)
        self.approval_review = review
        if review.has_changes:
            self._emit(f"  差异审阅: {self.redact(review.stats)}\n")
            for line in review.summary_lines(limit=4):
                self._emit(f"    {self.redact(line)}\n")
            for line in review.preview_lines(limit=7):
                self._emit(f"    {self.redact(line)}\n")
            self.activate_review(review, can_decide=True)
            self._emit(
                "  j/k 滚动 · PgUp/PgDn 翻页 · [/] 切换文件 · "
                "y 允许 · n 拒绝 · q 返回\n")
            return

        if review.notice:
            self._emit(f"  {self.redact(review.notice)}\n")
        self._emit(
            "  允许执行? [y]是 / [n]否 / [a]始终允许此命令（直接 Enter=否）\n")
        if self.alt_screen is not None and self.runner is not None:
            broker = getattr(self.runner, "approval_broker", None)
            queued = tuple(getattr(broker, "queued_requests", ()))
            title = f"审批 · {tool_call.name}"
            if queued:
                title += f" · 队列 {len(queued)}"
            self.overlays.push(ApprovalOverlay(
                title=title,
                detail=f"{self.redact(detail)}",
                queue=tuple(
                    f"{item.priority} {item.tool_call.name}"
                    for item in queued),
            ))
            self._render_overlay()

    async def handle_diff_command(self, arguments: str) -> bool:
        """Open or navigate the current approval/Git diff review."""
        if self.runner is None:
            return True
        try:
            parts = shlex.split(arguments) if arguments.strip() else []
        except ValueError as exc:
            self._emit(f"  [diff] 参数解析失败: {exc}")
            return True
        operation = parts[0].lower() if parts else ""

        if self.review_pager is None or not self.review_pager.active:
            if operation == "close":
                self.clear_review()
                return True
            if self.runner.pending is not None and self.approval_review is not None:
                self.activate_review(self.approval_review, can_decide=True)
            else:
                staged = operation == "staged"
                if operation not in {"", "staged", "refresh"}:
                    self._emit("  用法: /diff [staged|refresh|next|prev|file <n>|close]")
                    return True
                review = await asyncio.to_thread(
                    collect_git_review,
                    self.workspace_root,
                    staged=staged,
                    redactor=self.redactor,
                )
                self.git_review = review
                if not review.files:
                    self._emit(f"  [diff] {review.notice or '没有可审阅差异'}")
                    return True
                self.activate_review(review, can_decide=False)

        pager = self.review_pager
        if pager is None:
            return True
        if operation in {"close", "q"}:
            self.clear_review()
            self.refresh_panels(queue_size=len(self.runner.queue))
            return True
        if operation == "next":
            pager.switch_file(1)
        elif operation == "prev":
            pager.switch_file(-1)
        elif operation == "file":
            if len(parts) != 2:
                self._emit("  用法: /diff file <n>")
                return True
            try:
                index = max(1, int(parts[1])) - 1
            except ValueError:
                self._emit("  用法: /diff file <n>")
                return True
            pager.select_file(index)
        elif operation == "top":
            pager.go_start()
        elif operation == "end":
            pager.go_end()
        elif operation == "numbers":
            pager.toggle_line_numbers()
        elif operation in {"staged", "refresh"} and self.runner.pending is not None:
            pass
        elif operation in {"", "staged", "refresh"}:
            if operation != "":
                staged = operation == "staged"
                review = await asyncio.to_thread(
                    collect_git_review,
                    self.workspace_root,
                    staged=staged,
                    redactor=self.redactor,
                )
                self.git_review = review
                if not review.files:
                    self._emit(f"  [diff] {review.notice or '没有可审阅差异'}")
                    return True
                self.activate_review(review, can_decide=False)
                pager = self.review_pager
        else:
            self._emit("  用法: /diff [staged|refresh|next|prev|file <n>|close]")
            return True

        if pager is not None:
            self.refresh_panels(queue_size=len(self.runner.queue))
            self._emit(f"  [diff] {pager.review.stats}")
            for line in pager.review.summary_lines(limit=4):
                self._emit(f"    {line}")
        return True


__all__ = ["TerminalPresenter"]
