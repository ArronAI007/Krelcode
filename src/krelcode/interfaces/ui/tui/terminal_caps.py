"""Terminal capability detection shared by links, images and keyboards."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal, Optional

ImageProtocol = Literal["kitty", "iterm2"]


@dataclass(frozen=True)
class TerminalCapabilities:
    images: Optional[ImageProtocol] = None
    true_color: bool = False
    hyperlinks: bool = False
    synchronized_output: bool = False


_CAPABILITIES: Optional[TerminalCapabilities] = None


def _probe_tmux_hyperlinks() -> bool:
    """Trust OSC 8 through tmux only when its client advertises forwarding."""
    try:
        result = subprocess.run(
            ["tmux", "display-message", "-p", "#{client_termfeatures}"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=0.25,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        return False
    return "hyperlinks" in {
        item.strip() for item in result.stdout.strip().split(",")
    }


def detect_capabilities(
    environ: Optional[Mapping[str, str]] = None,
    *,
    tmux_forwards_hyperlink: Callable[[], bool] = _probe_tmux_hyperlinks,
    platform: Optional[str] = None,
) -> TerminalCapabilities:
    """Detect stable terminal capabilities without sending queries."""
    env = os.environ if environ is None else environ
    term_program = env.get("TERM_PROGRAM", "").lower()
    terminal_emulator = env.get("TERMINAL_EMULATOR", "").lower()
    term = env.get("TERM", "").lower()
    color_term = env.get("COLORTERM", "").lower()
    true_color_hint = color_term in {"truecolor", "24bit"}
    current_platform = platform or sys.platform

    if env.get("TMUX") or term.startswith("tmux"):
        return TerminalCapabilities(
            images=None,
            true_color=true_color_hint,
            hyperlinks=tmux_forwards_hyperlink(),
            synchronized_output=False,
        )
    if term.startswith("screen"):
        return TerminalCapabilities(
            images=None,
            true_color=true_color_hint,
            hyperlinks=False,
            synchronized_output=False,
        )
    if (
        env.get("KITTY_WINDOW_ID")
        or term_program == "kitty"
        or term_program == "ghostty"
        or "ghostty" in term
        or bool(env.get("GHOSTTY_RESOURCES_DIR"))
        or bool(env.get("WEZTERM_PANE"))
        or term_program == "wezterm"
        or term_program == "warpterminal"
        or bool(env.get("WARP_SESSION_ID"))
        or bool(env.get("WARP_TERMINAL_SESSION_UUID"))
    ):
        return TerminalCapabilities(
            images="kitty",
            true_color=True,
            hyperlinks=True,
            synchronized_output=True,
        )
    if env.get("ITERM_SESSION_ID") or term_program in {"iterm.app", "iterm2"}:
        return TerminalCapabilities(
            images="iterm2",
            true_color=True,
            hyperlinks=True,
            synchronized_output=True,
        )
    if (
        env.get("WT_SESSION")
        or term_program in {"vscode", "alacritty"}
    ):
        return TerminalCapabilities(
            images=None,
            true_color=True,
            hyperlinks=True,
            synchronized_output=True,
        )
    if terminal_emulator == "jetbrains-jediterm":
        return TerminalCapabilities(
            images=None,
            true_color=True,
            hyperlinks=False,
            synchronized_output=False,
        )
    if current_platform == "win32":
        return TerminalCapabilities(
            images=None,
            true_color=True,
            hyperlinks=False,
            synchronized_output=False,
        )
    return TerminalCapabilities(
        images=None,
        true_color=true_color_hint,
        hyperlinks=False,
        synchronized_output=False,
    )


def get_capabilities() -> TerminalCapabilities:
    global _CAPABILITIES
    if _CAPABILITIES is None:
        _CAPABILITIES = detect_capabilities()
    return _CAPABILITIES


def set_capabilities(capabilities: Optional[TerminalCapabilities]) -> None:
    global _CAPABILITIES
    _CAPABILITIES = capabilities


def reset_capabilities_cache() -> None:
    set_capabilities(None)


def _clean_osc_text(value: str) -> str:
    return value.replace("\x1b", "").replace("\x07", "").replace("\n", "")


def format_hyperlink(
    text: str,
    url: str,
    *,
    enabled: Optional[bool] = None,
) -> str:
    """Render an OSC 8 link, falling back to visible text and URL."""
    supported = get_capabilities().hyperlinks if enabled is None else enabled
    safe_text = _clean_osc_text(text)
    safe_url = _clean_osc_text(url)
    if not supported or not safe_url:
        return safe_text if not safe_url else f"{safe_text} ({safe_url})"
    return f"\x1b]8;;{safe_url}\x1b\\{safe_text}\x1b]8;;\x1b\\"


__all__ = [
    "ImageProtocol",
    "TerminalCapabilities",
    "detect_capabilities",
    "format_hyperlink",
    "get_capabilities",
    "reset_capabilities_cache",
    "set_capabilities",
]
