"""Safe, deterministic status-line templating for the REPL.

Status lines are data, not shell commands. The renderer accepts only an explicit
set of placeholders, strips control characters, and never reads disk or spawns
processes during a redraw. This keeps a 150 ms refresh loop predictable and
prevents project configuration from turning the prompt into a command runner.
"""

from __future__ import annotations

import os
import re
import string
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from ..core.process import process_isolation_kwargs

# 顺序按"易被宽度截断"排列：动态状态 → 定位信息（目录/分支、provider/model）
# → 预算与权限。快捷键提示放在启动横幅里，不在每帧状态行重复。
DEFAULT_TEMPLATE = (
    "{status} · {cwd} · {provider_model} · {context} · {permission}"
)
ALLOWED_FIELDS = frozenset({
    "provider", "model", "provider_model", "permission", "session", "cwd",
    "status", "tokens", "context", "branch",
})
MAX_BRANCH_CHARS = 24

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_EMPTY_SEPARATOR = re.compile(r"(?:^|\s·\s)(?:\s·\s)+|^ · | · $")


@dataclass(frozen=True)
class StatusLineOptions:
    enabled: bool = True
    template: str = DEFAULT_TEMPLATE
    separator: str = " · "
    max_length: int = 0

    @classmethod
    def from_config(cls, section: Any) -> "StatusLineOptions":
        data = section if isinstance(section, Mapping) else {}
        template = str(data.get("template") or DEFAULT_TEMPLATE)
        separator = str(data.get("separator") or " · ")
        try:
            max_length = int(data.get("max_length") or 0)
        except (TypeError, ValueError):
            max_length = 0
        return cls(
            enabled=bool(data.get("enabled", True)),
            template=template,
            separator=separator,
            max_length=max(0, max_length),
        )


class StatusLineRenderer:
    """Render one status line from a fixed set of runtime values."""

    def __init__(self, options: Optional[StatusLineOptions] = None) -> None:
        self.options = options or StatusLineOptions()
        self._formatter = string.Formatter()
        try:
            fields = [
                field_name
                for _, field_name, _, _ in self._formatter.parse(
                    self.options.template)
                if field_name
            ]
        except ValueError as exc:
            raise ValueError(f"status_line.template 非法: {exc}") from exc
        unknown = [field for field in fields if field not in ALLOWED_FIELDS]
        if unknown:
            raise ValueError(
                "status_line.template 包含未知变量: "
                + ", ".join(sorted(set(unknown))))
        self.fields = tuple(fields)

    def render(
        self,
        *,
        provider: str = "",
        model: str = "",
        permission: str = "",
        session: str = "",
        cwd: str = "",
        status: str = "",
        tokens: str | int = "",
        context: str = "",
        branch: str = "",
    ) -> str:
        if not self.options.enabled:
            return ""
        clean_provider = _clean(provider)
        clean_model = _clean(model)
        values = {
            "provider": clean_provider,
            "model": clean_model,
            "provider_model": _provider_model(clean_provider, clean_model),
            "permission": _clean(permission),
            "session": _clean(session),
            "cwd": _clean(cwd),
            "status": _clean(status),
            "tokens": _clean(tokens),
            "context": _clean(context),
            "branch": _clean(branch),
        }
        try:
            rendered = self.options.template.format_map(values)
        except (KeyError, ValueError, AttributeError):
            # A malformed user template should degrade to a useful status line,
            # never take down the REPL.
            rendered = DEFAULT_TEMPLATE.format_map(values)
        rendered = _clean(rendered)
        rendered = _normalize_separators(rendered, self.options.separator)
        if self.options.max_length:
            rendered = _truncate(rendered, self.options.max_length)
        return rendered


def _collapse_path(text: str, max_chars: int) -> str:
    """Collapse the middle of a long ``~``-relative path, keeping its tail.

    A status row is one line wide: ``~/a/b/c/d/e/f`` should degrade to
    ``~/…/e/f`` rather than pushing ``provider/model`` off the row. Absolute
    paths outside the home directory are left untouched — their root carries
    meaning, and the REPL truncates the row as a last resort.
    """
    if not text or max_chars <= 0 or len(text) <= max_chars:
        return text
    if not text.startswith("~"):
        return text
    parts = [part for part in text.split("/") if part and part != "~"]
    marker = "~/…/"
    tail: list[str] = []
    for part in reversed(parts):
        candidate = [part, *tail]
        if tail and len(marker) + len("/".join(candidate)) > max_chars:
            break
        tail = candidate
        if len(marker) + len("/".join(tail)) > max_chars:
            tail = tail[1:]
            break
    return marker + "/".join(tail) if tail else "~"


def _provider_model(provider: str, model: str) -> str:
    """`provider/model`, degrading gracefully when one side is missing."""
    if provider and model:
        return f"{provider}/{model}"
    return provider or model


def format_cwd(
    cwd: str | Path,
    home: str | Path | None = None,
    branch: str = "",
    *,
    max_chars: int = 40,
) -> str:
    """Compact working directory for a status line.

    Inside the home directory the path becomes ``~/sub/dir`` (``~`` for the home
    directory itself); outside it stays absolute. The git branch is appended as
    ``(branch)`` only when known, mirroring the pi footer layout.
    """
    raw = str(cwd or "").strip()
    if not raw:
        text = ""
    else:
        path = Path(raw).expanduser()
        home_root = (
            Path(home).expanduser() if home is not None else Path.home()
        )
        text = raw
        try:
            relative = path.relative_to(home_root)
        except ValueError:
            text = str(path)
        else:
            text = "~" if str(relative) in {"", "."} else f"~/{relative}"
    text = _collapse_path(text, max_chars)
    branch_text = _clean(branch)
    if len(branch_text) > MAX_BRANCH_CHARS:
        branch_text = branch_text[:MAX_BRANCH_CHARS - 1] + "…"
    if text and branch_text:
        return f"{text} ({branch_text})"
    return text or branch_text


def read_git_branch(workspace_root: str | Path) -> str:
    """Read the current branch once for a session; never called on redraw."""
    cwd = Path(workspace_root).expanduser()
    if not cwd.is_dir():
        return ""
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "branch", "--show-current"],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
            env=_safe_git_env(),
            **process_isolation_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    branch = result.stdout.strip().splitlines()
    return branch[0] if branch else ""


def _safe_git_env() -> dict[str, str]:
    # Git branch lookup needs PATH/HOME and local git configuration, but not
    # the coding agent's model credentials.
    result: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if any(marker in upper for marker in (
                "API_KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")):
            continue
        result[key] = value
    return result


def _clean(value: Any) -> str:
    text = str(value or "")
    text = _CONTROL.sub("", text)
    return " ".join(text.split())


def _normalize_separators(text: str, separator: str) -> str:
    if separator != " · ":
        return text.strip()
    text = re.sub(r"(?:\s*·\s*){2,}", " · ", text)
    text = re.sub(r"^[·\s]+", "", text)
    text = re.sub(r"[·\s]+$", "", text)
    return text.strip()


def _truncate(text: str, width: int) -> str:
    if len(text) <= width:
        return text
    if width <= 1:
        return text[:width]
    return text[:width - 1] + "…"


__all__ = [
    "ALLOWED_FIELDS",
    "DEFAULT_TEMPLATE",
    "format_cwd",
    "StatusLineOptions",
    "StatusLineRenderer",
    "read_git_branch",
]
