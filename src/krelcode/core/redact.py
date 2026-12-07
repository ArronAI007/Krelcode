"""密钥脱敏：把已解析的敏感值（如 LLM API key）从输出/落盘文本中替换为 ***。

使用方：ui.StreamRenderer（终端输出）、session.SessionRecorder（JSONL 落盘）、
以及 -m/--output-format json 的直接打印路径。

放在 core：纯字符串变换、零依赖，ui/session 两层都已依赖 core。
"""

from __future__ import annotations

import re
from typing import Iterable, List, Optional, Tuple

MASK = "***"
# 太短的秘密不脱敏：防止误把常见短词（如模型名/提示词片段）整体打码。
MIN_SECRET_LEN = 6

_COOKIE_HEADER_RE = re.compile(
    r"(?i)\b((?:set-)?cookie\s*:\s*).*?"
    r"(?=(?:\s+(?:authorization|proxy-authorization|api[_-]?key|"
    r"access[_-]?token|auth[_-]?token|secret|password)\s*[:=])|$)"
)
_KEY_VALUE_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|"
    r"token|"
    r"client[_-]?secret|secret|password|passwd|cookie|set-cookie|authorization|"
    r"proxy-authorization|private[_-]?key)"
    r"(\s*[:=]\s*)(?:(?:bearer|basic|token)\s+)?([^\s,;]+)"
)
_TOKEN_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}\b"),
    re.compile(
        r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?"
        r"-----END [A-Z ]*PRIVATE KEY-----",
        re.DOTALL,
    ),
)


def redact_obvious_secrets(text: Optional[str]) -> str:
    """Mask common credential shapes without requiring a known secret value."""
    value = str(text or "")
    if not value:
        return ""
    value = _COOKIE_HEADER_RE.sub(
        lambda match: match.group(1) + MASK, value)
    value = _KEY_VALUE_SECRET_RE.sub(
        lambda match: match.group(1) + match.group(2) + MASK, value)
    for pattern in _TOKEN_PATTERNS:
        value = pattern.sub(MASK, value)
    return value


def _secret_spans(text: str, secrets: Iterable[str]) -> Iterable[tuple[int, int]]:
    for secret in secrets:
        start = text.find(secret)
        while start >= 0:
            yield start, start + len(secret)
            start = text.find(secret, start + 1)
    for pattern in (*_TOKEN_PATTERNS, _COOKIE_HEADER_RE, _KEY_VALUE_SECRET_RE):
        for match in pattern.finditer(text):
            yield match.start(), match.end()


def _safe_stream_cut(text: str, cut: int, secrets: Iterable[str]) -> int:
    """Move a flush boundary left when it would split a credential."""
    for start, end in _secret_spans(text, secrets):
        if start < cut < end:
            return start
    # A private key block can span many small chunks. Keep the whole block
    # buffered until its END marker arrives, even when no pattern matches yet.
    begin = text.rfind("-----BEGIN")
    if begin >= 0 and "-----END" not in text[begin:]:
        return min(cut, begin)
    return cut


class StreamingRedactor:
    """Incrementally redact live tool output without splitting secrets.

    Known secrets and built-in token patterns may straddle two provider chunks.
    The caller keeps a raw suffix; this helper only releases a prefix after
    checking that no match spans the boundary. ``flush()`` handles the final
    suffix when the tool completes.
    """

    def __init__(self, redactor: "SecretRedactor", *, hold: int = 256) -> None:
        self._redactor = redactor
        known = max((len(secret) for secret in redactor.secrets), default=0)
        # A flush boundary must never fall inside a known credential or a
        # common token pattern. 256 covers the built-in API/JWT patterns.
        self._hold = max(256, int(hold), known)
        self._pending = ""

    def feed(self, text: str) -> str:
        self._pending += text
        cut = max(0, len(self._pending) - self._hold)
        if cut <= 0:
            return ""
        cut = _safe_stream_cut(
            self._pending, cut, self._redactor.secrets)
        if cut <= 0:
            return ""
        raw = self._pending[:cut]
        self._pending = self._pending[cut:]
        return self._redactor.redact(raw)

    def flush(self) -> str:
        if not self._pending:
            return ""
        text = self._redactor.redact(self._pending)
        self._pending = ""
        return text


class SecretRedactor:
    """持有少量敏感明文，统一做 replace 脱敏；永不打印/导出这些明文。"""

    def __init__(self, secrets: Optional[Iterable[str]] = None) -> None:
        self._secrets: List[str] = []
        for s in secrets or ():
            self.add(s)

    def add(self, secret: Optional[str]) -> None:
        if secret and len(secret) >= MIN_SECRET_LEN and secret not in self._secrets:
            self._secrets.append(secret)

    @property
    def secrets(self) -> Tuple[str, ...]:
        """只读副本（元组），供测试/诊断；调用方不得打印明文。"""
        return tuple(self._secrets)

    def redact(self, text: Optional[str]) -> str:
        out = redact_obvious_secrets(text)
        if not self._secrets:
            return out
        for s in self._secrets:
            if s in out:
                out = out.replace(s, MASK)
        return out
