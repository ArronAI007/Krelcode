"""Typed configuration reading: issue reporting and per-value coercion.

Split out of ``core.settings``: the section dataclasses are shapes, while
``_Reader`` plus the value coercion helpers are the mechanism that turns an
untyped TOML mapping into those shapes (tolerating bad values by recording a
``SettingsIssue`` instead of raising).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import (
    Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple,
)


DEFAULT_MAX_STEPS = 64
DEFAULT_CONTEXT_MAX_TOKENS = 100_000
DEFAULT_MAX_TOKENS = DEFAULT_CONTEXT_MAX_TOKENS


@dataclass(frozen=True)
class AgentQuotaOverride:
    max_concurrent: Optional[int] = None
    max_tokens_per_task: Optional[int] = None
    max_cost_usd_per_task: Optional[float] = None


@dataclass(frozen=True)
class GatewayQuotaSettings:
    """Single-user process-wide gateway quota policy."""

    enabled: bool = True
    max_concurrent: int = 2
    max_requests_per_minute: int = 120
    max_tokens_per_minute: int = 400_000
    max_cost_usd_per_task: float = 0.0
    window_seconds: float = 60.0
    provider_max_requests_per_minute: int = 60
    provider_max_tokens_per_minute: int = 200_000
    priority_reserve_ratio: float = 0.2
    agent_max_concurrent: int = 8
    agent_max_tokens_per_task: int = 0
    agent_max_cost_usd_per_task: float = 0.0
    agent_limits: Mapping[str, AgentQuotaOverride] = field(
        default_factory=dict)
    adaptive_concurrency_enabled: bool = True
    adaptive_min_concurrency: int = 1
    adaptive_initial_concurrency: int = 2
    adaptive_max_concurrency: int = 8
    adaptive_increase_after_successes: int = 3
    adaptive_decrease_factor: float = 0.5

    @classmethod
    def from_config(
        cls,
        data: object,
        issues: list[SettingsIssue],
    ) -> "GatewayQuotaSettings":
        r = _Reader("gateway.quota", data, issues)
        agent_limits: dict[str, AgentQuotaOverride] = {}
        raw_agents = _mapping(r.raw("agents"))
        for name, value in raw_agents.items():
            if not isinstance(value, Mapping):
                continue
            ar = _Reader(f"gateway.quota.agents.{name}", value, issues)
            agent_limits[str(name)] = AgentQuotaOverride(
                max_concurrent=(max(0, ar.number("max_concurrent", 0))
                                if ar.has("max_concurrent") else None),
                max_tokens_per_task=(max(0, ar.number("max_tokens_per_task", 0))
                                     if ar.has("max_tokens_per_task") else None),
                max_cost_usd_per_task=(
                    max(0.0, ar.real("max_cost_usd_per_task", 0.0))
                    if ar.has("max_cost_usd_per_task") else None),
            )
        return cls(
            enabled=r.flag("enabled", True),
            max_concurrent=max(1, r.number("max_concurrent", 2)),
            max_requests_per_minute=max(
                1, r.number("max_requests_per_minute", 120)),
            max_tokens_per_minute=max(
                1, r.number("max_tokens_per_minute", 400_000)),
            max_cost_usd_per_task=max(
                0.0, r.real("max_cost_usd_per_task", 0.0)),
            window_seconds=max(1.0, r.real("window_seconds", 60.0)),
            provider_max_requests_per_minute=max(
                0, r.number("provider_max_requests_per_minute", 60)),
            provider_max_tokens_per_minute=max(
                0, r.number("provider_max_tokens_per_minute", 200_000)),
            priority_reserve_ratio=min(
                0.95, max(0.0, r.real("priority_reserve_ratio", 0.2))),
            agent_max_concurrent=max(
                0, r.number("agent_max_concurrent", 8)),
            agent_max_tokens_per_task=max(
                0, r.number("agent_max_tokens_per_task", 0)),
            agent_max_cost_usd_per_task=max(
                0.0, r.real("agent_max_cost_usd_per_task", 0.0)),
            agent_limits=agent_limits,
            adaptive_concurrency_enabled=r.flag(
                "adaptive_concurrency_enabled", True),
            adaptive_min_concurrency=max(
                1, r.number("adaptive_min_concurrency", 1)),
            adaptive_initial_concurrency=max(
                1, r.number("adaptive_initial_concurrency", 2)),
            adaptive_max_concurrency=max(
                1, r.number("adaptive_max_concurrency", 8)),
            adaptive_increase_after_successes=max(
                1, r.number("adaptive_increase_after_successes", 3)),
            adaptive_decrease_factor=min(
                0.95, max(
                    0.1, r.real("adaptive_decrease_factor", 0.5))),
        )


@dataclass(frozen=True)
class SettingsIssue:
    """One tolerated configuration problem, reported instead of raised."""

    section: str
    key: str
    expected: str
    actual_type: str

    def as_text(self) -> str:
        return (
            f"[{self.section}] {self.key} 期望 {self.expected}，"
            f"实际为 {self.actual_type}；已使用默认值"
        )


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    return default


def _int(value: object, default: int) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _float(value: object, default: float) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return default
    return default


def _text(value: object, default: str) -> str:
    return value if isinstance(value, str) else default


def _tables(value: object) -> Tuple[Mapping[str, object], ...]:
    """Coerce a list of tables, dropping non-mapping entries."""
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(item for item in value if isinstance(item, Mapping))


def _texts(value: object) -> Tuple[str, ...]:
    if isinstance(value, str):
        items: Sequence[object] = (value,)
    elif isinstance(value, (list, tuple)):
        items = value
    else:
        items = ()
    return tuple(
        dict.fromkeys(
            str(item).strip() for item in items if str(item).strip()
        )
    )


class _Reader:
    """Reads one section, coercing values and collecting tolerated issues."""

    __slots__ = ("section_name", "data", "issues")

    def __init__(
        self,
        section: str,
        data: object,
        issues: list[SettingsIssue],
    ) -> None:
        self.section_name = section
        self.issues = issues
        self.declares_table(data)
        self.data = _mapping(data)

    def raw(self, key: str) -> object:
        return self.data.get(key)

    def has(self, key: str) -> bool:
        return key in self.data

    def _report(self, key: str, expected: str, value: object) -> None:
        self.issues.append(SettingsIssue(
            section=self.section_name,
            key=key,
            expected=expected,
            actual_type=type(value).__name__,
        ))

    def flag(self, key: str, default: bool) -> bool:
        if key not in self.data:
            return default
        value = self.data[key]
        if isinstance(value, bool):
            return value
        coerced = _bool(value, default)
        if not isinstance(value, (bool, str)) and not isinstance(value, (int, float)):
            self._report(key, "bool", value)
        return coerced

    def number(self, key: str, default: int) -> int:
        if key not in self.data:
            return default
        value = self.data[key]
        coerced = _int(value, default)
        if not isinstance(value, int) or isinstance(value, bool):
            self._report(key, "int", value)
        return coerced

    def real(self, key: str, default: float) -> float:
        if key not in self.data:
            return default
        value = self.data[key]
        coerced = _float(value, default)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            self._report(key, "float", value)
        return coerced

    def text(self, key: str, default: str = "") -> str:
        if key not in self.data:
            return default
        value = self.data[key]
        if isinstance(value, str):
            return value
        self._report(key, "str", value)
        return default

    def texts(self, key: str, default: Tuple[str, ...] = ()) -> Tuple[str, ...]:
        if key not in self.data:
            return default
        value = self.data[key]
        if isinstance(value, str):
            return (value.strip(),) if value.strip() else default
        if isinstance(value, (list, tuple)):
            return _texts(value)
        self._report(key, "list[str]", value)
        return default

    def declares_table(self, value: object) -> bool:
        """Record an issue when a whole section is not a table."""
        if value is None or isinstance(value, Mapping):
            return True
        self._report("<section>", "table", value)
        return False

    def section(self, key: str) -> Mapping[str, object]:
        value = self.data.get(key)
        if value is None:
            return {}
        if isinstance(value, Mapping):
            return value
        self._report(key, "table", value)
        return {}
