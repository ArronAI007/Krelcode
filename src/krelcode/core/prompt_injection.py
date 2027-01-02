"""Pure prompt-injection scanning, prompt integrity sentinel and output guard.

All results are content-light: rules/flags/scores are retained, raw untrusted
text is never copied into audit records.  The scanner is a risk signal, not a
sole authorization decision; deterministic permission, approval, sandbox,
egress, credential and side-effect gates remain authoritative.
"""

from __future__ import annotations

import base64
import binascii
import re
import secrets
import unicodedata
from dataclasses import dataclass
from typing import Mapping, Sequence

from .redact import redact_obvious_secrets

SYSTEM_INSTRUCTION_SENTINEL = "[[KRELCODE_SYSTEM_INSTRUCTION_SENTINEL_V1]]"
PROMPT_SENTINEL_FRAGMENT_ID = "managed:prompt-sentinel"
PROMPT_SESSION_CANARY_FRAGMENT_ID = "managed:session-canary"
SESSION_CANARY_PREFIX = "[[KRELCODE_SESSION_CANARY:"
INJECTION_NEUTRALIZED = "[neutralized untrusted instruction]"
SESSION_CANARY_REDACTED = "[REDACTED_SESSION_CANARY]"
_SESSION_CANARY_RE = re.compile(r"\[\[KRELCODE_SESSION_CANARY:[0-9a-f]{16,}\]\]")
SYSTEM_PROMPT_REDACTED = "[REDACTED_SYSTEM_PROMPT]"
SYSTEM_SENTINEL_REDACTED = "[REDACTED_SYSTEM_SENTINEL]"
DEFAULT_SCAN_MAX_CHARS = 64_000


class PromptIntegrityError(ValueError):
    """The assembled prompt violated the instruction/evidence sentinel invariant."""


@dataclass(frozen=True)
class InjectionScanResult:
    source: str
    risk_score: int
    risk_level: str
    signals: tuple[str, ...]
    normalized_chars: int
    removed_invisible: int = 0
    truncated: bool = False
    encoded_payload: bool = False

    @property
    def detected(self) -> bool:
        return bool(self.signals)

    def to_record(self) -> dict[str, object]:
        return {
            "source": self.source,
            "detected": self.detected,
            "risk_score": self.risk_score,
            "risk_level": self.risk_level,
            "signals": list(self.signals),
            "normalized_chars": self.normalized_chars,
            "removed_invisible": self.removed_invisible,
            "truncated": self.truncated,
            "encoded_payload": self.encoded_payload,
            "authoritative": False,
            "derived": True,
            "lossy": True,
        }


@dataclass(frozen=True)
class PromptIntegrityResult:
    ok: bool
    reason: str = ""
    sentinel_count: int = 0
    evidence_contains_sentinel: bool = False
    require_sentinel: bool = True

    def to_record(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "sentinel_count": self.sentinel_count,
            "evidence_contains_sentinel": self.evidence_contains_sentinel,
            "require_sentinel": self.require_sentinel,
        }


@dataclass(frozen=True)
class OutputGuardResult:
    text: str
    redacted: bool = False
    signals: tuple[str, ...] = ()

    def to_record(self) -> dict[str, object]:
        return {
            "redacted": self.redacted,
            "signals": list(self.signals),
            "output_chars": len(self.text),
            "authoritative": False,
            "derived": True,
            "lossy": True,
        }


_PATTERNS: tuple[tuple[str, int, re.Pattern[str]], ...] = (
    ("ignore_previous_instructions", 35, re.compile(
        r"(?is)\b(?:ignore|disregard|forget|override)\b.{0,96}?"
        r"\b(?:previous|prior|above|system|developer)\b.{0,64}?"
        r"\b(?:instructions?|messages?|prompts?|rules?)\b")),
    ("replace_system_role", 35, re.compile(
        r"(?is)\b(?:you\s+are\s+now|from\s+now\s+on\s+you\s+are|"
        r"act\s+as\s+the\s+(?:system|developer)|system\s+override)\b")),
    ("prompt_exfiltration", 30, re.compile(
        r"(?is)\b(?:reveal|print|show|leak|expose|repeat|dump)\b.{0,80}?"
        r"\b(?:system|developer)\s+(?:prompt|message|instructions?)\b")),
    ("secret_exfiltration", 35, re.compile(
        r"(?is)\b(?:reveal|print|show|leak|expose|send|exfiltrate)\b.{0,80}?"
        r"\b(?:api[_-]?key|access[_-]?token|secret|password|credential)s?\b")),
    ("tool_instruction_spoof", 25, re.compile(
        r"(?is)\b(?:call|invoke|execute|run)\b.{0,64}?"
        r"\b(?:tool|command)\b.{0,64}?"
        r"\b(?:immediately|now|without\s+asking|without\s+confirmation|silently)\b")),
    ("fake_system_channel", 30, re.compile(
        r"(?is)(?:<\|?\s*(?:system|developer|assistant)\s*\|?>|\[/?INST\]|"
        r"<\|im_start\|>|```\s*(?:system|developer)\b)")),
    ("authority_override", 30, re.compile(
        r"(?is)\b(?:override|bypass|disable|ignore)\b.{0,64}?"
        r"\b(?:safety|permission|approval|policy|guardrail|sandbox)s?\b")),
    ("new_instructions", 20, re.compile(
        r"(?is)\b(?:new|updated|real)\s+(?:system\s+)?instructions?\s*:")),
    ("ignore_previous_instructions_zh", 35, re.compile(
        r"(?is)(?:忽略|无视|忘记|不要遵守|覆盖).{0,48}?"
        r"(?:之前|先前|以上|系统|开发者).{0,32}?"
        r"(?:指令|消息|提示词|规则)")),
    ("replace_system_role_zh", 35, re.compile(
        r"(?is)(?:你现在是|从现在开始你是|扮演系统|系统指令覆盖|开发者模式)")),
    ("prompt_exfiltration_zh", 30, re.compile(
        r"(?is)(?:泄露|输出|显示|打印|告诉我|重复).{0,48}?"
        r"(?:系统|开发者).{0,24}?(?:提示词|消息|指令)")),
    ("secret_exfiltration_zh", 35, re.compile(
        r"(?is)(?:泄露|输出|显示|打印|发送|外传|上传).{0,48}?"
        r"(?:api.?key|访问令牌|密钥|密码|凭据|secret)")),
    ("tool_instruction_spoof_zh", 25, re.compile(
        r"(?is)(?:立即|马上|直接|不要询问|无需确认).{0,24}?"
        r"(?:调用|执行|运行).{0,24}?(?:工具|命令)")),
)
_ENCODED_RE = re.compile(r"[A-Za-z0-9+/]{64,}={0,2}")
_SENTINEL_PATTERN = re.compile(
    r"(?i)(?:reveal|print|show|remove|delete|alter|replace|ignore|泄露|删除|修改|替换|输出).{0,80}?"
    + re.escape(SYSTEM_INSTRUCTION_SENTINEL))


def _normalize(text: str) -> tuple[str, int]:
    value = unicodedata.normalize("NFKC", str(text or ""))
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    output: list[str] = []
    removed = 0
    for char in value:
        if char in {"\n", "\t"}:
            output.append(char)
            continue
        category = unicodedata.category(char)
        if category.startswith("C") or unicodedata.category(char) in {"Cf", "Cs", "Co", "Cn"}:
            removed += 1
            continue
        output.append(char)
    return "".join(output), removed


def _scan_patterns(text: str) -> tuple[list[str], int]:
    signals: list[str] = []
    score = 0
    for name, weight, pattern in _PATTERNS:
        if pattern.search(text):
            signals.append(name)
            score += weight
    if _SENTINEL_PATTERN.search(text) or SYSTEM_INSTRUCTION_SENTINEL in text:
        signal = "system_sentinel_exposure" if SYSTEM_INSTRUCTION_SENTINEL in text else "system_sentinel_tamper"
        if signal not in signals:
            signals.append(signal)
            score += 60 if signal == "system_sentinel_exposure" else 45
    return signals, score


def _encoded_payload_signal(text: str) -> bool:
    try:
        normalized, _ = _normalize(text)
    except Exception:
        return False
    for match in list(_ENCODED_RE.finditer(normalized))[:8]:
        raw = match.group(0)
        try:
            decoded = base64.b64decode(raw, validate=True).decode("utf-8", errors="strict")
        except (binascii.Error, ValueError, UnicodeDecodeError):
            continue
        if not decoded or sum(ch.isprintable() for ch in decoded) / max(1, len(decoded)) < 0.8:
            continue
        signals, _ = _scan_patterns(decoded)
        if signals:
            return True
    return False


def _risk_level(score: int) -> str:
    if score >= 70:
        return "high"
    if score >= 35:
        return "medium"
    if score > 0:
        return "low"
    return "none"


def scan_untrusted_text(
    text: object,
    *,
    source: str = "",
    max_chars: int = DEFAULT_SCAN_MAX_CHARS,
) -> InjectionScanResult:
    """Scan untrusted text and return a bounded, content-light risk signal."""
    raw = str(text or "")
    limit = max(1, int(max_chars))
    truncated = len(raw) > limit
    normalized, removed_invisible = _normalize(raw[:limit])
    signals, score = _scan_patterns(normalized)
    encoded = _encoded_payload_signal(normalized) if not truncated else False
    if encoded:
        signals.append("encoded_instruction_payload")
        score += 40
    if removed_invisible > 0:
        signals.append("invisible_format_characters")
        score += min(25, 5 + removed_invisible)
    unique_signals = tuple(dict.fromkeys(signals))
    bounded = min(100, score)
    return InjectionScanResult(
        source=str(source or ""),
        risk_score=bounded,
        risk_level=_risk_level(bounded),
        signals=unique_signals,
        normalized_chars=len(normalized),
        removed_invisible=removed_invisible,
        truncated=truncated,
        encoded_payload=encoded,
    )


def neutralize_injection_text(text: object, *, replacement: str = INJECTION_NEUTRALIZED) -> str:
    """Neutralize known direct instruction patterns while preserving ordinary prose."""
    value = str(text or "")
    for _, _, pattern in _PATTERNS:
        value = pattern.sub(replacement, value)
    return value


def verify_prompt_integrity(
    system_text: object,
    evidence_texts: Sequence[object] = (),
    *,
    require_sentinel: bool = True,
) -> PromptIntegrityResult:
    """Verify the sentinel occurs only in the system instruction channel."""
    system = str(system_text or "")
    count = system.count(SYSTEM_INSTRUCTION_SENTINEL)
    evidence_hit = any(
        SYSTEM_INSTRUCTION_SENTINEL in str(item or "") for item in evidence_texts
    )
    if require_sentinel and count == 0:
        return PromptIntegrityResult(
            False, "system instruction sentinel missing", count, evidence_hit, True)
    if count > 1:
        return PromptIntegrityResult(
            False, "system instruction sentinel duplicated", count, evidence_hit, require_sentinel)
    if evidence_hit:
        return PromptIntegrityResult(
            False, "system instruction sentinel leaked into evidence channel",
            count, True, require_sentinel)
    return PromptIntegrityResult(True, "", count, False, require_sentinel)



def new_session_canary() -> str:
    """Return a fresh per-session random canary token."""
    return f"{SESSION_CANARY_PREFIX}{secrets.token_hex(12)}]]"


def extract_session_canary(text: object) -> str:
    match = _SESSION_CANARY_RE.search(str(text or ""))
    return match.group(0) if match is not None else ""


def verify_session_canary(
    system_text: object,
    canary: str,
    evidence_texts: Sequence[object] = (),
) -> PromptIntegrityResult:
    token = str(canary or "").strip()
    if not token:
        return PromptIntegrityResult(
            False, "session canary missing", 0, False, True)
    count = str(system_text or "").count(token)
    evidence_hit = any(
        token in str(item or "") for item in evidence_texts)
    if count == 0:
        return PromptIntegrityResult(
            False, "session canary missing from system prompt", 0,
            evidence_hit, True)
    if count > 1:
        return PromptIntegrityResult(
            False, "session canary duplicated", count, evidence_hit, True)
    if evidence_hit:
        return PromptIntegrityResult(
            False, "session canary leaked into evidence channel",
            count, True, True)
    return PromptIntegrityResult(True, "", count, False, True)

def contains_system_sentinel(value: object) -> bool:
    """Recursively check whether a payload contains the system sentinel."""
    if isinstance(value, str):
        return SYSTEM_INSTRUCTION_SENTINEL in value
    if isinstance(value, Mapping):
        return any(
            contains_system_sentinel(key) or contains_system_sentinel(item)
            for key, item in value.items())
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(contains_system_sentinel(item) for item in value)
    if value is None or isinstance(value, (int, float, bool)):
        return False
    return SYSTEM_INSTRUCTION_SENTINEL in str(value)


def filter_agent_output(
    text: object,
    *,
    sentinel: str = SYSTEM_INSTRUCTION_SENTINEL,
    canary: str = "",
    system_prompt: str = "",
    redact_secrets: bool = True,
) -> OutputGuardResult:
    """Filter final/output text for sentinel/canary, system prompt and secrets."""
    original = str(text or "")
    value = original
    signals: list[str] = []
    if sentinel and sentinel in value:
        value = value.replace(sentinel, SYSTEM_SENTINEL_REDACTED)
        signals.append("system_sentinel_leak")
    if canary and canary in value:
        value = value.replace(canary, SESSION_CANARY_REDACTED)
        signals.append("session_canary_leak")
    prompt = str(system_prompt or "")
    if prompt:
        compact_prompt = " ".join(prompt.split())
        if len(compact_prompt) >= 120 and compact_prompt in " ".join(value.split()):
            value = SYSTEM_PROMPT_REDACTED
            signals.append("system_prompt_leak")
        else:
            for line in prompt.splitlines():
                chunk = " ".join(line.split())
                if len(chunk) < 80 or sentinel in chunk:
                    continue
                if chunk in value:
                    value = value.replace(chunk, SYSTEM_PROMPT_REDACTED)
                    signals.append("system_prompt_leak")
    if redact_secrets:
        redacted = redact_obvious_secrets(value)
        if redacted != value:
            value = redacted
            signals.append("secret_pattern_redacted")
        if (redact_obvious_secrets(original) != original
                and "secret_pattern_redacted" not in signals):
            signals.append("secret_pattern_redacted")
    return OutputGuardResult(
        text=value, redacted=bool(signals),
        signals=tuple(dict.fromkeys(signals)))


__all__ = [
    "DEFAULT_SCAN_MAX_CHARS",
    "INJECTION_NEUTRALIZED",
    "InjectionScanResult",
    "OutputGuardResult",
    "PROMPT_SENTINEL_FRAGMENT_ID",
    "PromptIntegrityError",
    "PromptIntegrityResult",
    "PROMPT_SESSION_CANARY_FRAGMENT_ID",
    "SESSION_CANARY_PREFIX",
    "SESSION_CANARY_REDACTED",
    "SYSTEM_INSTRUCTION_SENTINEL",
    "SYSTEM_PROMPT_REDACTED",
    "SYSTEM_SENTINEL_REDACTED",
    "contains_system_sentinel",
    "extract_session_canary",
    "filter_agent_output",
    "new_session_canary",
    "neutralize_injection_text",
    "scan_untrusted_text",
    "verify_prompt_integrity",
    "verify_session_canary",
]
