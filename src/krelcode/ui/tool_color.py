"""终端颜色常量与 diff/markdown 兼容上色函数。"""

from __future__ import annotations

GREEN = "\x1b[32m"
RED = "\x1b[31m"
CYAN = "\x1b[36m"
DIM = "\x1b[2m"
BOLD = "\x1b[1m"
RESET = "\x1b[0m"


def colorize_diff(text: str, enabled: bool = True) -> str:
    """unified diff 上色：+绿 -红 @@青。"""
    if not enabled:
        return text
    out = []
    for line in text.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            out.append(DIM + line + RESET)
        elif line.startswith("+"):
            out.append(GREEN + line + RESET)
        elif line.startswith("-"):
            out.append(RED + line + RESET)
        elif line.startswith("@@"):
            out.append(CYAN + line + RESET)
        else:
            out.append(line)
    return "\n".join(out)


def colorize_markdown(text: str, enabled: bool = True) -> str:
    """Compatibility wrapper around the terminal Markdown renderer."""
    from .terminal_markdown import render_markdown
    return render_markdown(text, enabled)
