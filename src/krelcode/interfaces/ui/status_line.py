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
from functools import lru_cache
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from krelcode.core.process import process_isolation_kwargs
from .tui.graphemes import truncate_columns

# 顺序按"易被宽度截断"排列：动态状态 → 定位信息（目录/分支、provider/model）
# → 预算与权限。快捷键提示放在启动横幅里，不在每帧状态行重复。
DEFAULT_TEMPLATE = "{status} · {cwd} · {context} · {permission}"
#: 右上角（pi 的页脚右侧）：模型 + 推理标记；右对齐由 render(width=…) 完成
DEFAULT_RIGHT_TEMPLATE = "{provider_model} ● {thinking}"
ALLOWED_FIELDS = frozenset({
    "provider", "model", "provider_model", "permission", "session", "cwd",
    "status", "tokens", "context", "branch", "thinking",
})
MAX_BRANCH_CHARS = 24

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_EMPTY_SEPARATOR = re.compile(r"(?:^|\s·\s)(?:\s·\s)+|^ · | · $")


@dataclass(frozen=True)
class StatusLineOptions:
    enabled: bool = True
    template: str = DEFAULT_TEMPLATE
    #: 右侧块（右对齐到状态行末尾）；空串表示不要右侧块
    right_template: str = DEFAULT_RIGHT_TEMPLATE
    separator: str = " · "
    max_length: int = 0

    @classmethod
    def from_config(cls, section: Any) -> "StatusLineOptions":
        data = section if isinstance(section, Mapping) else {}
        template = str(data.get("template") or DEFAULT_TEMPLATE)
        right_template = str(
            data.get("right_template", DEFAULT_RIGHT_TEMPLATE))
        separator = str(data.get("separator") or " · ")
        try:
            max_length = int(data.get("max_length") or 0)
        except (TypeError, ValueError):
            max_length = 0
        return cls(
            enabled=bool(data.get("enabled", True)),
            template=template,
            right_template=right_template,
            separator=separator,
            max_length=max(0, max_length),
        )


class StatusLineRenderer:
    """Render one status line from a fixed set of runtime values."""

    def __init__(self, options: Optional[StatusLineOptions] = None) -> None:
        self.options = options or StatusLineOptions()
        self._formatter = string.Formatter()
        fields = self._template_fields(self.options.template, "template")
        right_fields = self._template_fields(
            self.options.right_template, "right_template")
        self.fields = tuple(fields)
        self.right_fields = tuple(right_fields)

    def _template_fields(self, template: str, label: str) -> list[str]:
        try:
            fields = [
                field_name
                for _, field_name, _, _ in self._formatter.parse(template)
                if field_name
            ]
        except ValueError as exc:
            raise ValueError(f"status_line.{label} 非法: {exc}") from exc
        unknown = [field for field in fields if field not in ALLOWED_FIELDS]
        if unknown:
            raise ValueError(
                f"status_line.{label} 包含未知变量: "
                + ", ".join(sorted(set(unknown))))
        return fields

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
        thinking: str = "",
        width: int = 0,
        two_space_prefix: bool = False,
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
            "thinking": _clean(thinking),
        }
        rendered = self._format(self.options.template, values, DEFAULT_TEMPLATE)
        right = self._drop_right(values)
        variants = [right]
        if right and "thinking" in self.right_fields:
            # 窄终端先丢 thinking（模型身份比推理强度重要）
            minimal = _drop_empty_marker(self._format(
                self.options.right_template,
                {**values, "thinking": ""}, ""))
            if minimal and minimal != right:
                variants.append(minimal)
        # 宿主会给状态行加两格前缀，并留 1 列避免自动换行
        limit = width - (2 if two_space_prefix else 0) - 1 if width > 0 else 0
        if self.options.max_length:
            # max_length 是整行的硬上限：右对齐必须在这个预算里完成
            limit = min(limit, self.options.max_length) if limit > 0 \
                else self.options.max_length
        if right and limit > 0:
            return _fit_right_aligned(rendered, variants, limit,
                                      self.options.separator)
        if right:
            rendered = (
                f"{rendered} {self.options.separator.strip()} {right}"
                if rendered else right
            )
        if limit > 0:
            # 单行兜底：没有右块时也不许超过终端宽度（否则 dock 会把它切掉）
            rendered = truncate_columns(rendered, limit)
        return rendered

    def _drop_right(self, values: Mapping[str, str]) -> str:
        """右侧块；模板里已经自己带模型时不再重复。"""
        if "provider_model" in self.fields or "model" in self.fields:
            return ""
        return _drop_empty_marker(
            self._format(self.options.right_template, values, ""))

    def _format(
        self, template: str, values: Mapping[str, str], fallback: str,
    ) -> str:
        if not template:
            return ""
        try:
            rendered = template.format_map(values)
        except (KeyError, ValueError, AttributeError):
            # A malformed user template should degrade to a useful status line,
            # never take down the REPL.
            rendered = fallback.format_map(values) if fallback else ""
        rendered = _clean(rendered)
        return _normalize_separators(rendered, self.options.separator)


#: 左块至少保留的列数（再窄就整体截断，右块也会被放弃）。
MIN_LEFT_COLUMNS = 8


def _fit_right_aligned(
    left: str,
    variants: list[str],
    width: int,
    separator: str = " · ",
) -> str:
    """把右块贴到右边缘，并保证整行 ≤ width。

    窄终端上的降级顺序（每一级都要先能放下才用）：
    完整右块 → 去掉 thinking 的右块 → 截断右块 → 整体截断。
    旧实现只做到"左块抖动"，右块放不下时会把两者拼成超长行，最后由 dock
    截掉 —— 用户看到的是"模型名突然消失"，且 status 的计算全白做。
    """
    budget = width - MIN_LEFT_COLUMNS - 1
    right = ""
    if budget > 0:
        for candidate in variants:
            if candidate and _display_width(candidate) <= budget:
                right = candidate
                break
        if not right:
            longest = max(variants, key=_display_width, default="")
            if longest:
                right = truncate_columns(longest, budget)
    if not right:
        return truncate_columns(left, width)
    gap = width - _display_width(left) - _display_width(right)
    if gap >= 1:
        return left + " " * gap + right
    available = width - _display_width(right) - 1
    if available >= MIN_LEFT_COLUMNS:
        return truncate_columns(left, available) + " " + right
    joined = f"{left}{separator}{right}" if left else right
    return truncate_columns(joined, width)


def _collapse_path(text: str, max_chars: int) -> str:
    """Collapse the middle of a long ``~``-relative path, keeping its tail.

    A status row is one line wide: ``~/a/b/c/d/e/f`` should degrade to
    ``~/…/e/f`` rather than pushing ``provider/model`` off the row. Absolute
    paths outside the home directory are left untouched — their root carries
    meaning, and the REPL truncates the row as a last resort.
    """
    if not text or max_chars <= 0 or _display_width(text) <= max_chars:
        return text
    if not text.startswith("~"):
        return text
    parts = [part for part in text.split("/") if part and part != "~"]
    marker = "~/…/"
    tail: list[str] = []
    for part in reversed(parts):
        candidate = [part, *tail]
        if tail and _display_width(marker + "/".join(candidate)) > max_chars:
            break
        tail = candidate
        if _display_width(marker + "/".join(tail)) > max_chars:
            tail = tail[1:]
            break
    if not tail:
        return "~"
    # 单段本身超宽时按列截断，避免 CJK 目录名把整行顶宽
    return truncate_columns(marker + "/".join(tail), max_chars)


@lru_cache(maxsize=4096)
def _display_width(text: str) -> int:
    """显示宽度（右对齐用）；CJK 按 2 列。状态行每帧重复测量同一串。"""
    import unicodedata

    return sum(
        2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _drop_empty_marker(text: str) -> str:
    """清掉模板占位为空后留下的 ``●``/分隔符（例如不支持推理时）。"""
    if not text:
        return ""
    cleaned = re.sub(r"\s*●\s*$", "", text)      # 末尾的空标记
    cleaned = re.sub(r"(?:\s*●\s*)+", " ● ", cleaned)  # 连续标记收敛成一个
    return cleaned.strip(" ·")


#: 推理强度：官方/常见取值的展示名
_REASONING_LABELS = {
    "minimal": "最低",
    "low": "低",
    "medium": "中",
    "mid": "中",
    "high": "高",
    "xhigh": "极高",
    "max": "最高",
    "off": "关闭",
    "none": "关闭",
    "auto": "自动",
    "default": "默认",
}


def format_reasoning(effort: str = "", budget: object | None = None) -> str:
    """``推理 高`` / ``推理 8k tok`` / ``推理 默认``.

    The value comes from the provider configuration (``generation.reasoning_effort``
    for OpenAI-compatible endpoints, ``thinking_budget`` for Anthropic). When the
    provider only reports "supports reasoning" we still spell out the state
    instead of printing a bare marker.
    """
    effort_text = str(effort or "").strip()
    label = _REASONING_LABELS.get(effort_text.lower(), effort_text)
    budget_text = ""
    tokens = _budget_tokens(budget)
    if tokens > 0:
        budget_text = f"{_compact_tokens(tokens)} tok"
    if label and budget_text:
        return f"推理 {label} · {budget_text}"
    if label:
        return f"推理 {label}"
    if budget_text:
        return f"推理 {budget_text}"
    return "推理 默认"


def _budget_tokens(budget: object | None) -> int:
    """配置里的 thinking_budget 可能是 int、数字字符串或缺失。"""
    if isinstance(budget, bool) or budget is None:
        return 0
    if isinstance(budget, (int, float)):
        return int(budget)
    if isinstance(budget, str):
        try:
            return int(budget.strip())
        except ValueError:
            return 0
    return 0


def _compact_tokens(value: int) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.0f}M"
    if value >= 1_000:
        text = f"{value / 1_000:.1f}"
        return f"{text.rstrip('0').rstrip('.')}k"
    return str(value)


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
    branch_placeholder: str = "",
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
    if not branch_text and branch_placeholder:
        # 目录不在 git 仓库里：仍然满足 pwd(分支) 的形状，并说明为什么没有分支
        branch_text = _clean(branch_placeholder)
    if text and branch_text:
        # 用户要求的形状：pwd(main)，紧贴目录（不额外加空格）
        return f"{text}({branch_text})"
    return text or branch_text


def git_branch_state(workspace_root: str | Path) -> tuple[str, str]:
    """Return ``(branch, state)`` for a working directory.

    ``state`` is ``"repo"`` with a branch, ``"detached"`` for a detached HEAD and
    ``"no-git"`` when the directory is not a git repository at all. Read once per
    session; never called from a redraw.
    """
    cwd = Path(workspace_root).expanduser()
    if not cwd.is_dir():
        return "", "no-git"
    inside = _git(cwd, ["rev-parse", "--is-inside-work-tree"])
    if inside.strip() != "true":
        return "", "no-git"
    branch = _git(cwd, ["branch", "--show-current"]).strip().splitlines()
    return (branch[0], "repo") if branch else ("", "detached")


def _git(cwd: Path, args: list[str]) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
            env=_safe_git_env(),
            **process_isolation_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout if result.returncode == 0 else ""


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
    return truncate_columns(text, width)


__all__ = [
    "format_reasoning",
    "ALLOWED_FIELDS",
    "DEFAULT_TEMPLATE",
    "format_cwd",
    "git_branch_state",
    "StatusLineOptions",
    "StatusLineRenderer",
    "read_git_branch",
]
