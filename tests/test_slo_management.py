"""SLO rules, error budgets, burn-rate, alert routing and background monitor."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from krelcode.contracts.outcome import (
    BusinessOutcome,
    OutcomeEvaluationReport,
    OutcomeSource,
    OutcomeStatus,
    UserFeedback,
)
from krelcode.core.layout import WorkspaceLayout
from krelcode.interfaces.webui.store import DashboardStore
from krelcode.observability.metrics import (
    SLOAlert,
    SLOBurnRateWindow,
    SLOMonitor,
    SLORule,
    SLORuleSet,
    SLOScope,
    SLOThresholds,
)
from krelcode.observability.models import EventEnvelope
from krelcode.observability.outcomes import OutcomeEvaluator, OutcomeStore
from krelcode.observability.retention import (
    SLOAlertManager,
    SLOBackgroundMonitor,
)
from krelcode.observability.settings import (
    SLOAlertRoute,
    SLOConfig,
    SLONotifier,
)
from krelcode.scheduling.benchmarks.release_policy import ReleasePolicy


def _outcome(
    outcome_id: str,
    *,
    status: OutcomeStatus,
    recorded_at: float,
    accepted: bool = True,
    service: str = "checkout",
    endpoint: str = "POST /pay",
    batch: str = "",
    trace_id: str = "",
) -> BusinessOutcome:
    return BusinessOutcome(
        outcome_id=outcome_id,
        trace_id=trace_id or outcome_id.ljust(32, "a")[:32],
        task_id=f"task-{outcome_id}",
        status=status,
        source=OutcomeSource.BUSINESS_SYSTEM,
        user_feedback=UserFeedback(accepted=accepted),
        metadata={"service": service, "endpoint": endpoint},
        release_batch_id=batch,
        recorded_at=recorded_at,
    )


def _event(
    trace_id: str,
    *,
    name: str,
    timestamp: float,
    kind: str = "state",
    payload: dict[str, object] | None = None,
) -> EventEnvelope:
    return EventEnvelope(
        run_id="run-1",
        sequence=1,
        timestamp=timestamp,
        kind=kind,
        name=name,
        trace_id=trace_id,
        payload=payload or {},
    )


def test_scoped_rules_and_error_budget_burn_rate_evaluation() -> None:
    thresholds = SLOThresholds(
        min_samples=1,
        min_success_rate=0.4,
        min_user_acceptance_rate=0.0,
        max_rework_rate=1.0,
        max_error_rate=1.0,
        max_p95_latency_ms=1_000_000.0,
        max_average_cost_usd=1_000.0,
    )
    custom = SLORule(
        rule_id="checkout-slo",
        scope=SLOScope(service="checkout", endpoint="POST /pay"),
        thresholds=replace(thresholds, min_success_rate=0.99),
        burn_rate_windows=(SLOBurnRateWindow(
            "fast", 300.0, 3600.0, 14.4, "critical"),),
        error_budget_metric="success_rate",
        error_budget_window_seconds=3600.0,
    )
    monitor = SLOMonitor(
        thresholds,
        ruleset=SLORuleSet(
            default_rule=SLORule(thresholds=thresholds),
            rules=(custom,),
        ),
    )
    outcomes = (
        _outcome("failed-1", status=OutcomeStatus.FAILED,
                 recorded_at=1_900.0, service="checkout"),
        _outcome("ok-1", status=OutcomeStatus.SUCCESS,
                 recorded_at=1_950.0, service="search",
                 endpoint="GET /search"),
    )
    snapshot = monitor.evaluate_all(outcomes, {}, now=2_000.0)
    assert snapshot.total == 2
    assert snapshot.rule_id == "default"
    assert len(snapshot.rules) == 1
    rule = snapshot.rules[0]
    assert rule.rule_id == "checkout-slo"
    assert rule.total == 1
    assert rule.scope["service"] == "checkout"
    assert rule.alerts
    assert any(
        alert.code == "slo_success_rate_below"
        for alert in rule.alerts
    )
    budget = rule.error_budgets[0]
    assert budget.metric == "success_rate"
    assert budget.exhausted is True
    assert budget.remaining_fraction == 0.0
    assert budget.burn_rate >= 100.0
    burn = rule.burn_rates[0]
    assert burn.breached is True
    assert any(
        alert.code == "slo_burn_rate_fast"
        for alert in rule.alerts
    )
    assert snapshot.healthy is False


def test_error_budget_window_filter_and_config_parsing() -> None:
    thresholds = SLOThresholds(
        min_samples=1,
        min_success_rate=0.99,
        min_user_acceptance_rate=0.0,
        max_rework_rate=1.0,
        max_error_rate=1.0,
    )
    rule = SLORule(
        thresholds=thresholds,
        burn_rate_windows=(SLOBurnRateWindow(
            "fast", 300.0, 3600.0, 14.4, "critical"),),
    )
    monitor = SLOMonitor(thresholds)
    outcomes = (
        _outcome("old-failure", status=OutcomeStatus.FAILED,
                 recorded_at=1_000.0),
    )
    snapshot = monitor.evaluate_all(outcomes, {}, now=2_000.0)
    # Outcome is only inside the long 3600s window, not the short 300s one.
    burn = snapshot.burn_rates[0]
    assert burn.short_burn_rate == 0.0
    assert burn.long_burn_rate >= 100.0
    assert burn.breached is False

    config = SLOConfig.from_mapping({
        "min_samples": 50,
        "min_success_rate": 0.95,
        "background_enabled": True,
        "background_interval_seconds": 30,
        "error_budget_window_seconds": 7200,
        "burn_rate_windows": [
            {"name": "fast", "short_window_seconds": 60,
             "long_window_seconds": 600, "burn_rate": 10,
             "severity": "critical"},
        ],
        "rules": [
            {
                "rule_id": "checkout",
                "service": "checkout",
                "endpoint": "POST /pay",
                "batch": "batch-canary",
                "min_success_rate": 0.99,
                "error_budget_metric": "error_rate",
                "max_error_rate": 0.01,
                "burn_rate_windows": [
                    {"name": "rule-fast", "short_window_seconds": 120,
                     "long_window_seconds": 1200, "burn_rate": 14.4,
                     "severity": "critical"},
                ],
            },
        ],
        "routes": [
            {"route_id": "pager", "min_severity": "critical",
             "rule_ids": ["checkout"], "target": "webhook",
             "url": "https://example.invalid/slo",
             "timeout_seconds": 3},
            {"route_id": "local", "min_severity": "warning",
             "target": "local"},
        ],
    })
    assert config.background_enabled is True
    assert config.background_interval_seconds == 30.0
    assert config.thresholds.min_samples == 50
    assert len(config.ruleset.rules) == 1
    parsed = config.ruleset.rules[0]
    assert parsed.rule_id == "checkout"
    assert parsed.scope.batch == "batch-canary"
    assert parsed.thresholds.min_success_rate == 0.99
    assert parsed.error_budget_metric == "error_rate"
    assert parsed.error_budget_window_seconds == 7200.0
    assert parsed.burn_rate_windows[0].name == "rule-fast"
    assert len(config.routes) == 2
    assert config.routes[0].target == "webhook"
    assert config.routes[0].timeout_seconds == 3.0
    assert rule.burn_rate_windows[0].burn_rate == 14.4


def test_alert_manager_routes_escalates_resolves_and_actions(tmp_path: Path) -> None:
    layout = WorkspaceLayout.for_workspace(tmp_path)
    sent: list[tuple[str, dict[str, object], float]] = []

    def transport(url, payload, timeout):
        sent.append((url, dict(payload), timeout))
        return True, ""

    config = SLOConfig(
        thresholds=SLOThresholds(
            min_samples=1,
            min_success_rate=0.0,
            min_user_acceptance_rate=0.0,
            max_rework_rate=1.0,
            max_error_rate=0.0,
            max_p95_latency_ms=1_000_000.0,
            max_average_cost_usd=1_000.0,
        ),
        notify_min_severity="critical",
        escalation_interval_seconds=100.0,
        max_escalations=2,
        routes=(
            SLOAlertRoute(
                route_id="pager",
                min_severity="critical",
                target="webhook",
                url="https://example.invalid/hook",
                timeout_seconds=2.0,
            ),
        ),
        incident_mode_on_critical="degraded",
        auto_rollback_on_critical=True,
    )
    transitions: list[tuple[str, str]] = []
    rollbacks: list[tuple[str, str]] = []
    hooks: list[dict[str, object]] = []

    class Controller:
        def transition_incident(self, mode: str, *, reason: str = "") -> object:
            transitions.append((mode, reason))
            return SimpleNamespace(to_dict=lambda: {"mode": mode})

    notifier = SLONotifier(layout, transport=transport, clock=lambda: 1_000.0)
    manager = SLOAlertManager(
        layout,
        config,
        notifier=notifier,
        incident_controller=Controller(),
        rollback_controller=lambda batch, reason: (
            rollbacks.append((batch, reason)) or {"rolled_back": batch}),
        action_hook=lambda payload: hooks.append(dict(payload)),
        clock=lambda: 1_000.0,
    )
    outcome = _outcome(
        "err-1", status=OutcomeStatus.SUCCESS, recorded_at=1_000.0,
        batch="batch-canary", trace_id="trace-err-1",
    )
    events = {
        "trace-err-1": (
            _event("trace-err-1", name="run_started", timestamp=900.0),
            _event("trace-err-1", name="run_failed", timestamp=950.0,
                   kind="error"),
        ),
    }
    snapshot = SLOMonitor(config.thresholds).evaluate_all(
        (outcome,), events, now=1_000.0)
    # Attach a scoped batch to the critical alert so rollback can fire.
    snapshot = replace(
        snapshot,
        rule_id="checkout",
        scope={"batch": "batch-canary"},
        alerts=tuple(
            replace(alert, rule_id="checkout",
                    scope={"batch": "batch-canary"})
            for alert in snapshot.alerts
        ),
    )

    first = manager.process(snapshot, now=1_000.0)
    assert first["active_count"] >= 1
    assert len(sent) == 1
    assert sent[0][0] == "https://example.invalid/hook"
    assert sent[0][1]["status"] == "open"
    assert transitions and transitions[0][0] == "degraded"
    assert rollbacks and rollbacks[0][0] == "batch-canary"
    assert hooks
    assert layout.slo_alert_state.is_file()
    notifications_path = layout.slo_notifications
    assert notifications_path.is_file()
    assert len(notifications_path.read_text(encoding="utf-8").splitlines()) == 1

    # Before the escalation interval: no new notification, occurrence counts up.
    second = manager.process(snapshot, now=1_050.0)
    assert len(sent) == 1
    active = second["active"][0]
    assert active["occurrences"] == 2
    assert active["escalation_level"] == 0

    # After interval: escalates once and notifies again.
    third = manager.process(snapshot, now=1_150.0)
    assert len(sent) == 2
    assert third["active"][0]["escalation_level"] == 1
    assert len(rollbacks) == 2  # action re-applied at new escalation level

    # Alert clears: resolved state and resolve notification are recorded.
    resolved_snapshot = replace(snapshot, alerts=())
    resolved = manager.process(resolved_snapshot, now=1_200.0)
    assert resolved["resolved_count"] == 1
    assert resolved["resolved"][0]["status"] == "resolved"
    assert len(sent) == 3
    assert sent[-1][1]["status"] == "resolved"


def test_background_monitor_persists_history_and_auto_degrades(tmp_path: Path) -> None:
    layout = WorkspaceLayout.for_workspace(tmp_path)
    store = OutcomeStore(tmp_path)
    outcome = store.record(_outcome(
        "failed-bg",
        status=OutcomeStatus.FAILED,
        recorded_at=1_000.0,
        service="checkout",
        endpoint="POST /pay",
        batch="batch-1",
        trace_id="trace-bg-1",
    ))
    run_dir = layout.observability_runs / "run-1"
    run_dir.mkdir(parents=True)
    events = (
        _event(outcome.trace_id, name="run_started", timestamp=900.0),
        _event(outcome.trace_id, name="run_failed", timestamp=950.0,
               kind="error"),
    )
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(event.to_dict()) for event in events) + "\n",
        encoding="utf-8",
    )
    transitions: list[tuple[str, str]] = []

    class Controller:
        def transition_incident(self, mode: str, *, reason: str = "") -> object:
            transitions.append((mode, reason))
            return SimpleNamespace(to_dict=lambda: {"mode": mode})

    config = SLOConfig(
        thresholds=SLOThresholds(
            min_samples=1,
            min_success_rate=0.99,
            min_user_acceptance_rate=0.0,
            max_rework_rate=1.0,
            max_error_rate=1.0,
            max_p95_latency_ms=1_000_000.0,
            max_average_cost_usd=1_000.0,
        ),
        background_enabled=True,
        background_interval_seconds=0.02,
        routes=(SLOAlertRoute(
            route_id="local", min_severity="critical", target="local"),),
        incident_mode_on_critical="degraded",
        auto_rollback_on_critical=False,
    )
    monitor = SLOBackgroundMonitor(
        tmp_path,
        config,
        incident_controller=Controller(),
        clock=lambda: 1_000.0,
    )
    snapshot = monitor.evaluate_once(now=1_000.0)
    assert snapshot.total == 1
    assert snapshot.healthy is False
    assert transitions
    assert transitions[0][0] == "degraded"
    history_path = layout.slo_history
    assert history_path.is_file()
    history = [
        json.loads(line) for line in
        history_path.read_text(encoding="utf-8").splitlines()
    ]
    assert history[-1]["timestamp"] == 1_000.0
    assert history[-1]["snapshot"]["healthy"] is False
    assert layout.slo_alert_state.is_file()

    assert monitor.start() is True
    time.sleep(0.06)
    monitor.close()
    assert not monitor.running
    assert monitor.evaluations >= 2


def test_dashboard_slo_exposes_rules_budgets_burn_and_alert_state(
    tmp_path: Path,
) -> None:
    store = DashboardStore(
        tmp_path,
        slo_config=SLOConfig.from_mapping({
            "min_success_rate": 0.99,
            "min_user_acceptance_rate": 0.0,
            "rules": [{
                "rule_id": "checkout",
                "service": "checkout",
                "min_success_rate": 0.99,
            }],
        }),
    )
    store.record_outcome({
        "trace_id": "a" * 32,
        "task_id": "task-1",
        "status": "failed",
        "source": "business_system",
        "metadata": {"service": "checkout", "endpoint": "POST /pay"},
    })
    snapshot = store.slo()
    assert snapshot["rule_id"] == "default"
    assert snapshot["error_budgets"][0]["metric"] == "success_rate"
    assert snapshot["burn_rates"]
    assert snapshot["rules"][0]["rule_id"] == "checkout"
    assert "alert_state" in snapshot


def test_release_policy_reuses_slo_thresholds() -> None:
    from krelcode.contracts.change_admission import (
        AdmissionDecision,
        AdmissionStatus,
    )
    from krelcode.contracts.evaluation_control import EvaluationRunManifest
    from krelcode.contracts.evaluation_release import ReleaseStatus

    decision = AdmissionDecision(
        status=AdmissionStatus.ADMITTED,
        candidate_id="candidate-1",
    )
    production = OutcomeEvaluationReport(
        total=100,
        success_rate=0.90,
        user_acceptance_rate=0.90,
        rework_rate=0.05,
        error_rate=0.02,
        p95_latency_ms=1000.0,
        average_cost_usd=0.10,
    )
    strict = SLOThresholds(
        min_success_rate=0.95,
        max_average_cost_usd=0.05,
    )
    recommendation = ReleasePolicy(strict).recommend(
        candidate_id="candidate-1",
        decision=decision,
        evaluation_manifest=None,
        production_evaluation=production,
        risk="low",
    )
    assert recommendation.status is not ReleaseStatus.RECOMMENDED
    # Once manifest is present, strict production thresholds reject.
    from krelcode.scheduling.benchmarks.evaluation_manifest import (
        build_evaluation_manifest,
    )

    manifest = build_evaluation_manifest(
        krelcode_version="0.81.0",
        dataset_hash="dataset-a",
        suite_hash="suite-a",
        provider="openai",
        model="gpt-test",
        generation={"temperature": 0},
        harness_release_id="harness-1",
        harness_release_hash="harness-hash",
        prompt_release_id="prompt-1",
        prompt_release_hash="prompt-hash",
        tool_catalog_hash="tools-hash",
        mcp_catalog_hash="mcp-hash",
        retry_policy={"max_attempts": 1},
        permission_mode="default",
        sandbox_backend="seatbelt",
        sandbox_image_digest="image-hash",
        network_policy="deny",
        resource_limits={"cpu": 2},
        environment_digest="environment-hash",
        scorer_registry_hash="scorer-hash",
        budget={"max_tokens": 10000},
        trials=3,
        seed=7,
    )
    rejected = ReleasePolicy(strict).recommend(
        candidate_id="candidate-1",
        decision=decision,
        evaluation_manifest=manifest,
        production_evaluation=production,
        risk="low",
    )
    assert rejected.status is ReleaseStatus.REJECT
    assert "success_rate" in rejected.metadata["production_outcome_issues"]
    assert "average_cost_usd" in rejected.metadata[
        "production_outcome_issues"]


def test_alert_manager_handles_scoped_rule_alerts(tmp_path: Path) -> None:
    layout = WorkspaceLayout.for_workspace(tmp_path)
    config = SLOConfig.from_mapping({
        "min_samples": 1,
        "min_success_rate": 0.0,
        "min_user_acceptance_rate": 0.0,
        "max_rework_rate": 1.0,
        "max_error_rate": 1.0,
        "max_p95_latency_ms": 1000000,
        "max_average_cost_usd": 1000,
        "notify_min_severity": "error",
        "routes": [{
            "route_id": "local",
            "min_severity": "error",
            "target": "local",
        }],
        "rules": [{
            "rule_id": "checkout",
            "service": "checkout",
            "min_success_rate": 0.99,
            "min_user_acceptance_rate": 0.0,
            "max_rework_rate": 1.0,
            "max_error_rate": 1.0,
            "max_p95_latency_ms": 1000000,
            "max_average_cost_usd": 1000,
        }],
    })
    monitor = SLOMonitor(config.thresholds, ruleset=config.ruleset)
    outcomes = (
        _outcome("checkout-failed", status=OutcomeStatus.FAILED,
                 recorded_at=1_000.0, service="checkout"),
        _outcome("search-ok", status=OutcomeStatus.SUCCESS,
                 recorded_at=1_000.0, service="search",
                 endpoint="GET /search"),
    )
    snapshot = monitor.evaluate_all(outcomes, {}, now=1_000.0)
    assert snapshot.rules and snapshot.rules[0].alerts
    manager = SLOAlertManager(layout, config, clock=lambda: 1_000.0)
    state = manager.process(snapshot, now=1_000.0)
    rule_ids = {item["rule_id"] for item in state["active"]}
    assert "checkout" in rule_ids
    assert layout.slo_alert_state.is_file()


def test_slo_scope_supports_agent_role_agent_id_and_provider() -> None:
    from krelcode.observability.metrics import ruleset_from_mapping

    ruleset = ruleset_from_mapping({
        "min_success_rate": 0.5,
        "rules": [
            {
                "rule_id": "reviewer-openai",
                "agent_id": "agent-1",
                "agent_role": "reviewer",
                "provider": "openai",
                "task_family": "coding",
                "model": "gpt-5",
            },
        ],
    })
    scope = ruleset.rules[0].scope
    assert scope.agent_id == "agent-1"
    assert scope.agent_role == "reviewer"
    assert scope.provider == "openai"
    assert scope.task_family == "coding"
    outcomes = (
        BusinessOutcome(
            outcome_id="scope-1",
            trace_id="t-1",
            task_id="task-1",
            status=OutcomeStatus.SUCCESS,
            source=OutcomeSource.BUSINESS_SYSTEM,
            task_family="coding",
            agent_id="agent-1",
            agent_role="reviewer",
            provider="openai",
            model="gpt-5",
        ),
        BusinessOutcome(
            outcome_id="scope-2",
            trace_id="t-2",
            task_id="task-2",
            status=OutcomeStatus.FAILED,
            source=OutcomeSource.BUSINESS_SYSTEM,
            task_family="coding",
            agent_id="agent-1",
            agent_role="reviewer",
            provider="anthropic",
            model="gpt-5",
        ),
    )
    snapshot = SLOMonitor(ruleset=ruleset).evaluate_all(outcomes, {})
    rule = snapshot.rules[0]
    assert rule.total == 1
    assert rule.outcome_evaluation.success_rate == 1.0
    assert rule.scope["provider"] == "openai"
    assert rule.scope["agent_role"] == "reviewer"
