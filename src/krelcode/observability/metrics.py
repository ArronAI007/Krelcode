"""Production SLO evaluation, error budgets, burn-rate and rule scopes."""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from types import MappingProxyType
from typing import Mapping, Sequence

from ..contracts.outcome import BusinessOutcome, OutcomeEvaluationReport
from .models import EventEnvelope

SEVERITY_RANK = {"warning": 1, "error": 2, "critical": 3}
SUPPORTED_BUDGET_METRICS = frozenset({
    "success_rate",
    "user_acceptance_rate",
    "rework_rate",
    "error_rate",
})
DEFAULT_ERROR_BUDGET_WINDOW_SECONDS = 30.0 * 24.0 * 3600.0

@dataclass(frozen=True)
class SLOThresholds:
    min_samples: int = 1
    min_success_rate: float = 0.8
    min_user_acceptance_rate: float = 0.7
    max_rework_rate: float = 0.2
    max_error_rate: float = 0.1
    max_p95_latency_ms: float = 120_000.0
    max_average_cost_usd: float = 5.0

@dataclass(frozen=True)
class SLOBurnRateWindow:
    """One multi-window multi-burn-rate rule."""

    name: str = "fast"
    short_window_seconds: float = 300.0
    long_window_seconds: float = 3600.0
    burn_rate: float = 14.4
    severity: str = "critical"
    metric: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", str(self.name or "fast").strip())
        object.__setattr__(
            self, "short_window_seconds",
            max(1.0, float(self.short_window_seconds or 300.0)))
        object.__setattr__(
            self, "long_window_seconds",
            max(
                float(self.short_window_seconds or 300.0),
                float(self.long_window_seconds or self.short_window_seconds or 3600.0),
            ))
        object.__setattr__(
            self, "burn_rate", max(0.0, float(self.burn_rate or 0.0)))
        severity = str(self.severity or "critical").strip().lower()
        if severity not in SEVERITY_RANK:
            severity = "critical"
        object.__setattr__(self, "severity", severity)
        metric = str(self.metric or "").strip()
        if metric and metric not in SUPPORTED_BUDGET_METRICS:
            metric = "success_rate"
        object.__setattr__(self, "metric", metric)

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "short_window_seconds": self.short_window_seconds,
            "long_window_seconds": self.long_window_seconds,
            "burn_rate": self.burn_rate,
            "severity": self.severity,
            "metric": self.metric,
        }

DEFAULT_BURN_RATE_WINDOWS: tuple[SLOBurnRateWindow, ...] = (
    SLOBurnRateWindow("fast", 300.0, 3600.0, 14.4, "critical"),
    SLOBurnRateWindow("slow", 1800.0, 21600.0, 6.0, "warning"),
)

@dataclass(frozen=True)
class SLOScope:
    """Selector matching production outcomes by service/endpoint/cohort."""

    service: str = ""
    endpoint: str = ""
    cohort: str = ""
    release_id: str = ""
    model: str = ""
    provider: str = ""
    agent_id: str = ""
    agent_role: str = ""
    task_family: str = ""
    release_stage: str = ""
    batch: str = ""

    def __post_init__(self) -> None:
        for name in (
            "service", "endpoint", "cohort", "release_id", "model",
            "provider", "agent_id", "agent_role",
            "task_family", "release_stage", "batch",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())

    @property
    def is_empty(self) -> bool:
        return not any((
            self.service, self.endpoint, self.cohort, self.release_id,
            self.model, self.provider, self.agent_id, self.agent_role,
            self.task_family, self.release_stage, self.batch,
        ))

    def to_dict(self) -> dict[str, object]:
        return {
            "service": self.service,
            "endpoint": self.endpoint,
            "cohort": self.cohort,
            "release_id": self.release_id,
            "model": self.model,
            "provider": self.provider,
            "agent_id": self.agent_id,
            "agent_role": self.agent_role,
            "task_family": self.task_family,
            "release_stage": self.release_stage,
            "batch": self.batch,
        }

    def matches(self, outcome: BusinessOutcome) -> bool:
        metadata = outcome.metadata if isinstance(
            outcome.metadata, Mapping) else {}
        values = {
            "service": str(metadata.get("service") or ""),
            "endpoint": str(metadata.get("endpoint") or ""),
            "cohort": outcome_cohort_key(outcome),
            "release_id": outcome.agent_release_id,
            "model": outcome.model,
            "provider": outcome.provider,
            "agent_id": outcome.agent_id,
            "agent_role": outcome.agent_role,
            "task_family": outcome.task_family,
            "release_stage": outcome.release_stage,
            "batch": outcome.release_batch_id,
        }
        for field_name, observed in values.items():
            expected = str(getattr(self, field_name) or "").strip()
            if not expected:
                continue
            if "*" in expected or "?" in expected:
                if not fnmatchcase(str(observed), expected):
                    return False
            elif str(observed) != expected:
                return False
        return True

def outcome_cohort_key(outcome: BusinessOutcome) -> str:
    return (
        f"release={outcome.agent_release_id or '-'}:"
        f"batch={outcome.release_batch_id or '-'}:"
        f"stage={outcome.release_stage or '-'}:"
        f"model={outcome.model or '-'}"
    )

@dataclass(frozen=True)
class SLORule:
    rule_id: str = "default"
    scope: SLOScope = field(default_factory=SLOScope)
    thresholds: SLOThresholds = field(default_factory=SLOThresholds)
    burn_rate_windows: tuple[SLOBurnRateWindow, ...] = (
        DEFAULT_BURN_RATE_WINDOWS)
    error_budget_metric: str = "success_rate"
    error_budget_window_seconds: float = (
        DEFAULT_ERROR_BUDGET_WINDOW_SECONDS)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "rule_id", str(self.rule_id or "default").strip())
        metric = str(self.error_budget_metric or "success_rate").strip()
        if metric not in SUPPORTED_BUDGET_METRICS:
            metric = "success_rate"
        object.__setattr__(self, "error_budget_metric", metric)
        object.__setattr__(
            self, "error_budget_window_seconds",
            max(1.0, float(self.error_budget_window_seconds or 0.0)))
        object.__setattr__(
            self, "burn_rate_windows", tuple(self.burn_rate_windows))

    def to_dict(self) -> dict[str, object]:
        return {
            "rule_id": self.rule_id,
            "scope": self.scope.to_dict(),
            "thresholds": thresholds_to_mapping(self.thresholds),
            "burn_rate_windows": [
                item.to_dict() for item in self.burn_rate_windows],
            "error_budget_metric": self.error_budget_metric,
            "error_budget_window_seconds": (
                self.error_budget_window_seconds),
        }

@dataclass(frozen=True)
class SLORuleSet:
    default_rule: SLORule = field(default_factory=SLORule)
    rules: tuple[SLORule, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "rules", tuple(self.rules))

    def matching_rules(self, outcome: BusinessOutcome) -> tuple[SLORule, ...]:
        return tuple(
            rule for rule in self.rules if rule.scope.matches(outcome))

    def to_dict(self) -> dict[str, object]:
        return {
            "default_rule": self.default_rule.to_dict(),
            "rules": [rule.to_dict() for rule in self.rules],
        }

@dataclass(frozen=True)
class ErrorBudgetSnapshot:
    metric: str
    objective: float
    window_seconds: float
    total: int
    bad_fraction: float
    allowed_bad_fraction: float
    burn_rate: float
    remaining_fraction: float
    exhausted: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "metric": self.metric,
            "objective": self.objective,
            "window_seconds": self.window_seconds,
            "total": self.total,
            "bad_fraction": self.bad_fraction,
            "allowed_bad_fraction": self.allowed_bad_fraction,
            "burn_rate": self.burn_rate,
            "remaining_fraction": self.remaining_fraction,
            "exhausted": self.exhausted,
        }

@dataclass(frozen=True)
class BurnRateSnapshot:
    name: str
    metric: str
    short_window_seconds: float
    long_window_seconds: float
    threshold: float
    severity: str
    short_burn_rate: float
    long_burn_rate: float
    short_total: int
    long_total: int
    breached: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "metric": self.metric,
            "short_window_seconds": self.short_window_seconds,
            "long_window_seconds": self.long_window_seconds,
            "threshold": self.threshold,
            "severity": self.severity,
            "short_burn_rate": self.short_burn_rate,
            "long_burn_rate": self.long_burn_rate,
            "short_total": self.short_total,
            "long_total": self.long_total,
            "breached": self.breached,
        }

@dataclass(frozen=True)
class SLOAlert:
    code: str
    severity: str
    metric: str
    current: float
    threshold: float
    message: str
    rule_id: str = ""
    scope: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "scope", MappingProxyType(dict(self.scope)))

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "severity": self.severity,
            "metric": self.metric,
            "current": self.current,
            "threshold": self.threshold,
            "message": self.message,
            "rule_id": self.rule_id,
            "scope": dict(self.scope),
        }

@dataclass(frozen=True)
class SLOSnapshot:
    total: int
    thresholds: SLOThresholds
    outcome_evaluation: OutcomeEvaluationReport
    alerts: tuple[SLOAlert, ...] = ()
    rule_id: str = "default"
    scope: Mapping[str, object] = field(default_factory=dict)
    error_budgets: tuple[ErrorBudgetSnapshot, ...] = ()
    burn_rates: tuple[BurnRateSnapshot, ...] = ()
    rules: tuple["SLOSnapshot", ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "scope", MappingProxyType(dict(self.scope)))
        object.__setattr__(self, "alerts", tuple(self.alerts))
        object.__setattr__(
            self, "error_budgets", tuple(self.error_budgets))
        object.__setattr__(self, "burn_rates", tuple(self.burn_rates))
        object.__setattr__(self, "rules", tuple(self.rules))

    @property
    def healthy(self) -> bool:
        return (
            not any(
                alert.severity in {"error", "critical"}
                for alert in self.alerts)
            and all(rule.healthy for rule in self.rules)
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "healthy": self.healthy,
            "rule_id": self.rule_id,
            "scope": dict(self.scope),
            "total": self.total,
            "thresholds": thresholds_to_mapping(self.thresholds),
            "metrics": self.outcome_evaluation.to_dict(),
            "alerts": [item.to_dict() for item in self.alerts],
            "error_budgets": [
                item.to_dict() for item in self.error_budgets],
            "burn_rates": [item.to_dict() for item in self.burn_rates],
            "rules": [item.to_dict() for item in self.rules],
        }

def thresholds_to_mapping(thresholds: SLOThresholds) -> dict[str, object]:
    return {
        key: getattr(thresholds, key)
        for key in (
            "min_samples",
            "min_success_rate",
            "min_user_acceptance_rate",
            "max_rework_rate",
            "max_error_rate",
            "max_p95_latency_ms",
            "max_average_cost_usd",
        )
    }

def _budget_values(
    report: OutcomeEvaluationReport,
    thresholds: SLOThresholds,
    metric: str,
) -> tuple[float, float]:
    if report.total <= 0:
        if metric == "user_acceptance_rate":
            return 0.0, max(0.0, 1.0 - thresholds.min_user_acceptance_rate)
        if metric == "rework_rate":
            return 0.0, max(0.0, thresholds.max_rework_rate)
        if metric == "error_rate":
            return 0.0, max(0.0, thresholds.max_error_rate)
        return 0.0, max(0.0, 1.0 - thresholds.min_success_rate)
    if metric == "user_acceptance_rate":
        return (
            max(0.0, 1.0 - report.user_acceptance_rate),
            max(0.0, 1.0 - thresholds.min_user_acceptance_rate),
        )
    if metric == "rework_rate":
        return (
            max(0.0, report.rework_rate),
            max(0.0, thresholds.max_rework_rate),
        )
    if metric == "error_rate":
        return (
            max(0.0, report.error_rate),
            max(0.0, thresholds.max_error_rate),
        )
    return (
        max(0.0, 1.0 - report.success_rate),
        max(0.0, 1.0 - thresholds.min_success_rate),
    )

def _burn_ratio(observed: float, allowed: float) -> float:
    if allowed <= 0.0:
        return 0.0 if observed <= 0.0 else 999.0
    return observed / allowed

def error_budget_snapshot(
    report: OutcomeEvaluationReport,
    thresholds: SLOThresholds,
    *,
    metric: str = "success_rate",
    window_seconds: float = DEFAULT_ERROR_BUDGET_WINDOW_SECONDS,
) -> ErrorBudgetSnapshot:
    resolved_metric = (
        metric if metric in SUPPORTED_BUDGET_METRICS else "success_rate")
    observed, allowed = _budget_values(
        report, thresholds, resolved_metric)
    burn = _burn_ratio(observed, allowed)
    remaining = (
        max(0.0, 1.0 - burn) if allowed > 0.0
        else (0.0 if observed > 0.0 else 1.0)
    )
    return ErrorBudgetSnapshot(
        metric=resolved_metric,
        objective=float(getattr(
            thresholds,
            {
                "success_rate": "min_success_rate",
                "user_acceptance_rate": "min_user_acceptance_rate",
                "rework_rate": "max_rework_rate",
                "error_rate": "max_error_rate",
            }[resolved_metric],
        )),
        window_seconds=float(window_seconds),
        total=int(report.total),
        bad_fraction=round(observed, 6),
        allowed_bad_fraction=round(allowed, 6),
        burn_rate=round(burn, 4),
        remaining_fraction=round(remaining, 6),
        exhausted=bool(observed >= allowed if allowed > 0.0 else observed > 0.0),
    )

def burn_rate_snapshot(
    short_report: OutcomeEvaluationReport,
    long_report: OutcomeEvaluationReport,
    thresholds: SLOThresholds,
    window: SLOBurnRateWindow,
    *,
    default_metric: str = "success_rate",
) -> BurnRateSnapshot:
    metric = window.metric or default_metric
    short_budget = error_budget_snapshot(
        short_report, thresholds, metric=metric,
        window_seconds=window.short_window_seconds)
    long_budget = error_budget_snapshot(
        long_report, thresholds, metric=metric,
        window_seconds=window.long_window_seconds)
    enough = short_budget.total > 0 and long_budget.total > 0
    breached = bool(
        enough
        and short_budget.burn_rate >= window.burn_rate
        and long_budget.burn_rate >= window.burn_rate
    )
    return BurnRateSnapshot(
        name=window.name,
        metric=metric,
        short_window_seconds=window.short_window_seconds,
        long_window_seconds=window.long_window_seconds,
        threshold=window.burn_rate,
        severity=window.severity,
        short_burn_rate=short_budget.burn_rate,
        long_burn_rate=long_budget.burn_rate,
        short_total=short_budget.total,
        long_total=long_budget.total,
        breached=breached,
    )

class SLOMonitor:
    def __init__(
        self,
        thresholds: SLOThresholds | None = None,
        *,
        ruleset: SLORuleSet | None = None,
    ) -> None:
        self.ruleset = ruleset or SLORuleSet(
            default_rule=SLORule(thresholds=thresholds or SLOThresholds()))
        self.thresholds = thresholds or self.ruleset.default_rule.thresholds

    def evaluate(
        self,
        report: OutcomeEvaluationReport,
        *,
        rule_id: str = "default",
        scope: Mapping[str, object] | None = None,
        thresholds: SLOThresholds | None = None,
        error_budgets: Sequence[ErrorBudgetSnapshot] = (),
        burn_rates: Sequence[BurnRateSnapshot] = (),
    ) -> SLOSnapshot:
        selected = thresholds or self.thresholds
        scope_map = dict(scope or {})
        alerts: list[SLOAlert] = []
        if report.total < selected.min_samples:
            alerts.append(SLOAlert(
                "insufficient_samples",
                "warning",
                "sample_size",
                float(report.total),
                float(selected.min_samples),
                "生产 Outcome 样本不足，SLO 结论不具统计意义",
            ))
        self._minimum(
            alerts, "success_rate", report.success_rate,
            selected.min_success_rate)
        self._minimum(
            alerts, "user_acceptance_rate", report.user_acceptance_rate,
            selected.min_user_acceptance_rate)
        self._maximum(
            alerts, "rework_rate", report.rework_rate,
            selected.max_rework_rate, "error")
        self._maximum(
            alerts, "error_rate", report.error_rate,
            selected.max_error_rate, "critical")
        self._maximum(
            alerts, "p95_latency_ms", report.p95_latency_ms,
            selected.max_p95_latency_ms, "warning")
        self._maximum(
            alerts, "average_cost_usd", report.average_cost_usd,
            selected.max_average_cost_usd, "warning")
        alerts = [
            replace(item, rule_id=rule_id, scope=scope_map)
            for item in alerts
        ]
        for item in burn_rates:
            if not item.breached:
                continue
            alerts.append(SLOAlert(
                code=f"slo_burn_rate_{item.name}",
                severity=item.severity,
                metric="burn_rate",
                current=round(min(
                    item.short_burn_rate, item.long_burn_rate), 4),
                threshold=item.threshold,
                message=(
                    f"burn rate {item.name} 超阈值 {item.threshold:g}: "
                    f"short={item.short_burn_rate:g} "
                    f"long={item.long_burn_rate:g}"),
                rule_id=rule_id,
                scope=scope_map,
            ))
        return SLOSnapshot(
            total=report.total,
            thresholds=selected,
            outcome_evaluation=report,
            alerts=tuple(alerts),
            rule_id=rule_id,
            scope=scope_map,
            error_budgets=tuple(error_budgets),
            burn_rates=tuple(burn_rates),
        )
    def evaluate_all(
        self,
        outcomes: Sequence[BusinessOutcome],
        events_by_trace: Mapping[str, Sequence[EventEnvelope]],
        *,
        now: float | None = None,
        admitted_only: bool = False,
    ) -> SLOSnapshot:
        from .outcomes import OutcomeEvaluator
        provided = tuple(outcomes)
        evaluator = OutcomeEvaluator()
        resolved_now = (
            float(now) if now is not None
            else max(
                (float(getattr(item, "recorded_at", 0.0) or 0.0)
                 for item in provided),
                default=0.0,
            )
        )
        if resolved_now <= 0.0:
            resolved_now = time.time()
        def evaluate_rule(rule: SLORule) -> SLOSnapshot:
            matched = tuple(
                item for item in provided if rule.scope.matches(item))
            report = evaluator.evaluate(
                matched, events_by_trace, admitted_only=admitted_only,
                min_samples=rule.thresholds.min_samples)
            budget = error_budget_snapshot(
                report, rule.thresholds,
                metric=rule.error_budget_metric,
                window_seconds=rule.error_budget_window_seconds)
            burns: list[BurnRateSnapshot] = []
            for window in rule.burn_rate_windows:
                short_items = _window_outcomes(
                    matched, resolved_now, window.short_window_seconds)
                long_items = _window_outcomes(
                    matched, resolved_now, window.long_window_seconds)
                short_report = evaluator.evaluate(
                    short_items, events_by_trace,
                    admitted_only=admitted_only,
                    min_samples=rule.thresholds.min_samples)
                long_report = evaluator.evaluate(
                    long_items, events_by_trace,
                    admitted_only=admitted_only,
                    min_samples=rule.thresholds.min_samples)
                burns.append(burn_rate_snapshot(
                    short_report, long_report, rule.thresholds, window,
                    default_metric=rule.error_budget_metric))
            return self.evaluate(
                report,
                rule_id=rule.rule_id,
                scope=rule.scope.to_dict(),
                thresholds=rule.thresholds,
                error_budgets=(budget,),
                burn_rates=tuple(burns),
            )
        default_snapshot = evaluate_rule(self.ruleset.default_rule)
        rule_snapshots = tuple(
            evaluate_rule(rule) for rule in self.ruleset.rules)
        return replace(default_snapshot, rules=rule_snapshots)
    @staticmethod
    def _minimum(
        alerts: list[SLOAlert],
        metric: str,
        current: float,
        threshold: float,
        severity: str = "error",
    ) -> None:
        if current >= threshold:
            return
        alerts.append(SLOAlert(
            f"slo_{metric}_below",
            severity,
            metric,
            current,
            threshold,
            f"{metric} {current:g} 低于阈值 {threshold:g}",
        ))
    @staticmethod
    def _maximum(
        alerts: list[SLOAlert],
        metric: str,
        current: float,
        threshold: float,
        severity: str,
    ) -> None:
        if current <= threshold:
            return
        alerts.append(SLOAlert(
            f"slo_{metric}_exceeded",
            severity,
            metric,
            current,
            threshold,
            f"{metric} {current:g} 超过阈值 {threshold:g}",
        ))
def _window_outcomes(
    outcomes: Sequence[BusinessOutcome],
    now: float,
    window_seconds: float,
) -> tuple[BusinessOutcome, ...]:
    cutoff = float(now) - max(0.0, float(window_seconds))
    selected: list[BusinessOutcome] = []
    for item in outcomes:
        recorded = float(getattr(item, "recorded_at", 0.0) or 0.0)
        if recorded <= 0.0 or recorded >= cutoff:
            selected.append(item)
    return tuple(selected)
def thresholds_from_mapping(
    raw: Mapping[str, object],
    *,
    defaults: SLOThresholds | None = None,
) -> SLOThresholds:
    defaults = defaults or SLOThresholds()
    return SLOThresholds(
        min_samples=_int(raw.get("min_samples"), defaults.min_samples),
        min_success_rate=_float(
            raw.get("min_success_rate"), defaults.min_success_rate),
        min_user_acceptance_rate=_float(
            raw.get("min_user_acceptance_rate"),
            defaults.min_user_acceptance_rate,
        ),
        max_rework_rate=_float(
            raw.get("max_rework_rate"), defaults.max_rework_rate),
        max_error_rate=_float(
            raw.get("max_error_rate"), defaults.max_error_rate),
        max_p95_latency_ms=_float(
            raw.get("max_p95_latency_ms"), defaults.max_p95_latency_ms),
        max_average_cost_usd=_float(
            raw.get("max_average_cost_usd"), defaults.max_average_cost_usd),
    )
def burn_rate_windows_from_mapping(
    raw: object,
    *,
    defaults: Sequence[SLOBurnRateWindow] = DEFAULT_BURN_RATE_WINDOWS,
) -> tuple[SLOBurnRateWindow, ...]:
    if not isinstance(raw, (list, tuple)):
        return tuple(defaults)
    windows: list[SLOBurnRateWindow] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or f"window-{index + 1}").strip()
        windows.append(SLOBurnRateWindow(
            name=name,
            short_window_seconds=_float(
                item.get("short_window_seconds"), 300.0),
            long_window_seconds=_float(
                item.get("long_window_seconds"), 3600.0),
            burn_rate=_float(
                item.get("burn_rate", item.get("threshold")), 14.4),
            severity=str(item.get("severity") or "critical"),
            metric=str(item.get("metric") or ""),
        ))
    return tuple(windows) or tuple(defaults)
def ruleset_from_mapping(
    raw: Mapping[str, object],
    *,
    defaults: SLOThresholds | None = None,
) -> SLORuleSet:
    base = thresholds_from_mapping(raw, defaults=defaults)
    default_windows = burn_rate_windows_from_mapping(
        raw.get("burn_rate_windows"))
    default_metric = str(raw.get("error_budget_metric") or "success_rate")
    default_window = _float(
        raw.get("error_budget_window_seconds"),
        DEFAULT_ERROR_BUDGET_WINDOW_SECONDS,
    )
    default_rule = SLORule(
        rule_id="default",
        scope=SLOScope(),
        thresholds=base,
        burn_rate_windows=default_windows,
        error_budget_metric=default_metric,
        error_budget_window_seconds=default_window,
    )
    raw_rules = raw.get("rules")
    items: list[object] = []
    if isinstance(raw_rules, (list, tuple)):
        items = list(raw_rules)
    elif isinstance(raw_rules, Mapping):
        for key, value in raw_rules.items():
            if isinstance(value, Mapping):
                items.append({"rule_id": str(key), **dict(value)})
    rules: list[SLORule] = []
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            continue
        nested = item.get("thresholds")
        merged: dict[str, object] = dict(item)
        if isinstance(nested, Mapping):
            merged = {**merged, **dict(nested)}
        thresholds = thresholds_from_mapping(merged, defaults=base)
        scope = SLOScope(
            service=str(item.get("service") or ""),
            endpoint=str(item.get("endpoint") or ""),
            cohort=str(item.get("cohort") or ""),
            release_id=str(item.get("release_id") or ""),
            model=str(item.get("model") or ""),
            provider=str(item.get("provider") or ""),
            agent_id=str(item.get("agent_id") or ""),
            agent_role=str(item.get("agent_role") or ""),
            task_family=str(item.get("task_family") or ""),
            release_stage=str(item.get("release_stage") or ""),
            batch=str(item.get("batch") or ""),
        )
        rules.append(SLORule(
            rule_id=str(
                item.get("rule_id") or item.get("id")
                or f"rule-{index + 1}").strip() or f"rule-{index + 1}",
            scope=scope,
            thresholds=thresholds,
            burn_rate_windows=burn_rate_windows_from_mapping(
                item.get("burn_rate_windows"), defaults=default_windows),
            error_budget_metric=str(
                item.get("error_budget_metric") or default_metric),
            error_budget_window_seconds=_float(
                item.get("error_budget_window_seconds"), default_window),
        ))
    return SLORuleSet(default_rule=default_rule, rules=tuple(rules))
def _int(value: object, default: int) -> int:
    try:
        return int(str(value)) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default
def _float(value: object, default: float) -> float:
    try:
        return float(str(value)) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default
__all__ = [
    "BurnRateSnapshot",
    "DEFAULT_BURN_RATE_WINDOWS",
    "DEFAULT_ERROR_BUDGET_WINDOW_SECONDS",
    "ErrorBudgetSnapshot",
    "SLOAlert",
    "SLOBurnRateWindow",
    "SLOMonitor",
    "SLORule",
    "SLORuleSet",
    "SLOScope",
    "SLOSnapshot",
    "SLOThresholds",
    "SUPPORTED_BUDGET_METRICS",
    "burn_rate_snapshot",
    "burn_rate_windows_from_mapping",
    "error_budget_snapshot",
    "outcome_cohort_key",
    "ruleset_from_mapping",
    "thresholds_from_mapping",
    "thresholds_to_mapping",
]
