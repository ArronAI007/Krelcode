"""Token consumption tracking and budget/rate alerts across Web UI data."""

from __future__ import annotations

import json
from pathlib import Path

from krelcode.contracts.cost_governance import TokenUsageRecord
from krelcode.core.layout import WorkspaceLayout
from krelcode.interfaces.webui.service import WebUIOptions
from krelcode.interfaces.webui.store import DashboardStore
from krelcode.observability.cost_governance import build_token_budget_report
from krelcode.observability.models import EventEnvelope, RunManifest
from krelcode.observability.settings import TokenBudgetConfig


def _record(
    timestamp: float,
    *,
    task: str,
    agent: str,
    tokens: int,
) -> TokenUsageRecord:
    return TokenUsageRecord(
        timestamp=timestamp,
        task_id=task,
        agent_id=agent,
        task_type="coding",
        provider="openai",
        model="gpt-5",
        input_tokens=tokens,
        output_tokens=0,
        cost_usd=0.001,
    )


def test_token_budget_config_parses_rules_and_windows() -> None:
    config = TokenBudgetConfig.from_mapping({
        "warning_ratio": 0.7,
        "critical_ratio": 0.9,
        "task_budget_tokens": 1_000,
        "agent_budget_tokens": 2_000,
        "window_budget_tokens": 5_000,
        "rate_spike_multiplier": 4.0,
        "rate_spike_min_tokens": 200,
        "rate_window_seconds": 30,
        "baseline_window_seconds": 600,
        "windows": [
            {"name": "1m", "seconds": 60, "budget_tokens": 1_500},
            {"name": "1h", "seconds": 3_600},
        ],
    })
    assert config.warning_ratio == 0.7
    assert config.critical_ratio == 0.9
    assert config.task_budget_tokens == 1_000
    assert config.agent_budget_tokens == 2_000
    assert config.rate_spike_multiplier == 4.0
    assert [item.name for item in config.windows] == ["1m", "1h"]
    assert config.windows[0].budget_tokens == 1_500
    assert config.windows[1].budget_tokens == 5_000
    assert config.to_dict()["windows"][0]["name"] == "1m"


def test_token_budget_report_tracks_tasks_agents_windows_and_alerts() -> None:
    config = TokenBudgetConfig.from_mapping({
        "warning_ratio": 0.8,
        "critical_ratio": 0.95,
        "task_budget_tokens": 700,
        "agent_budget_tokens": 1_000,
        "rate_spike_multiplier": 3.0,
        "rate_spike_min_tokens": 300,
        "rate_window_seconds": 60,
        "baseline_window_seconds": 3_600,
        "windows": [
            {"name": "1m", "seconds": 60, "budget_tokens": 1_000},
            {"name": "5m", "seconds": 300, "budget_tokens": 1_200},
        ],
    })
    records = (
        _record(950.0, task="task-1", agent="agent-1", tokens=600),
        _record(900.0, task="task-1", agent="agent-1", tokens=300),
        _record(900.0, task="task-2", agent="agent-2", tokens=100),
    )
    report = build_token_budget_report(records, config, now=1_000.0)
    assert report.total_tokens == 1_000
    assert report.attempts == 3
    assert [item.key for item in report.tasks] == ["task-1", "task-2"]
    assert report.tasks[0].total_tokens == 900
    assert report.agents[0].total_tokens == 900
    windows = {item.name: item for item in report.windows}
    assert windows["1m"].total_tokens == 600
    assert windows["1m"].status == "ok"
    assert windows["5m"].total_tokens == 1_000
    assert windows["5m"].status == "warning"
    codes = {alert.code for alert in report.alerts}
    assert "token_budget_task_critical" in codes
    assert "token_budget_agent_warning" in codes
    assert "token_budget_window_5m_warning" in codes
    assert "token_rate_spike" in codes
    assert report.healthy is False
    payload = report.to_dict()
    assert payload["tasks"][0]["key"] == "task-1"
    assert payload["agents"][0]["key"] == "agent-1"


def _write_run(tmp_path: Path) -> None:
    layout = WorkspaceLayout.for_workspace(tmp_path)
    run_dir = layout.observability_runs / "run-token"
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(json.dumps(RunManifest(
        run_id="run-token",
        started_at=90.0,
        workspace_root=str(tmp_path),
        code_version="1",
        provider="openai",
        model="gpt-5",
        run_mode="test",
        permission_mode="default",
        config_hash="c",
        tool_catalog_hash="t",
    ).to_dict()), encoding="utf-8")
    envelopes = [
        EventEnvelope(
            run_id="run-token",
            sequence=1,
            timestamp=100.0,
            kind="run",
            name="run_started",
            payload={
                "task_id": "task-run",
                "application": {
                    "metadata": {
                        "agent_id": "agent-run",
                        "task_type": "coding",
                    },
                },
            },
        ),
        EventEnvelope(
            run_id="run-token",
            sequence=2,
            timestamp=110.0,
            source_timestamp=110.0,
            kind="model",
            name="llm_attempt_completed",
            payload={
                "provider": "openai",
                "model": "gpt-5",
                "input_tokens": 100,
                "output_tokens": 50,
                "actual_cost_usd": 0.01,
                "usage_source": "provider",
            },
        ),
        EventEnvelope(
            run_id="run-token",
            sequence=3,
            timestamp=130.0,
            source_timestamp=130.0,
            kind="model",
            name="llm_attempt_completed",
            payload={
                "provider": "anthropic",
                "model": "claude",
                "task_id": "task-explicit",
                "agent_id": "agent-2",
                "task_type": "review",
                "input_tokens": 200,
                "output_tokens": 100,
                "actual_cost_usd": 0.02,
                "usage_source": "provider",
            },
        ),
    ]
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(item.to_dict()) for item in envelopes) + "\n",
        encoding="utf-8",
    )


def test_dashboard_store_exposes_token_budget_and_webui_config(
    tmp_path: Path,
) -> None:
    _write_run(tmp_path)
    config = TokenBudgetConfig.from_mapping({
        "task_budget_tokens": 100,
        "agent_budget_tokens": 50,
        "rate_spike_min_tokens": 1_000,
        "windows": [{"name": "5m", "seconds": 300, "budget_tokens": 400}],
    })
    store = DashboardStore(tmp_path, token_budget_config=config)
    payload = store.token_budget(now=150.0)
    assert payload["total_tokens"] == 450
    assert payload["attempts"] == 2
    tasks = {item["key"]: item for item in payload["tasks"]}
    assert tasks["task-run"]["total_tokens"] == 150
    assert tasks["task-explicit"]["total_tokens"] == 300
    agents = {item["key"]: item for item in payload["agents"]}
    assert agents["agent-run"]["total_tokens"] == 150
    assert agents["agent-2"]["total_tokens"] == 300
    assert payload["windows"][0]["total_tokens"] == 450
    codes = {item["code"] for item in payload["alerts"]}
    assert "token_budget_task_critical" in codes
    assert "token_budget_window_5m_critical" in codes

    options = WebUIOptions.from_args_and_config(
        args=type("Args", (), {"webui": False})(),
        config={
            "observability": {
                "token_budget": {
                    "task_budget_tokens": 123,
                    "windows": [{"name": "1m", "seconds": 60}],
                },
            },
        },
        interactive=False,
    )
    assert options.token_budget_config.task_budget_tokens == 123
    assert [item.name for item in options.token_budget_config.windows] == ["1m"]
