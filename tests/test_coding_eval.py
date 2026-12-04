"""Phase 3 / G2: repository-level coding evaluation suite."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from krelcode.benchmarks.coding_eval import (
    CodingEvalReport,
    CodingTask,
    TaskAction,
    TaskFile,
    TaskResult,
    _scripted_provider,
    compare_with_baseline,
    load_tasks,
    main,
    resolve_live_settings,
    run_suite,
    run_task,
)

ROOT = Path(__file__).resolve().parents[1]
TASKS = ROOT / "benchmarks" / "coding_tasks.toml"


def test_task_suite_is_fixed_and_unique() -> None:
    tasks = load_tasks(TASKS)

    assert len(tasks) >= 10
    ids = [task.id for task in tasks]
    assert len(ids) == len(set(ids))
    for task in tasks:
        assert task.files and task.verify_argv
        assert task.max_steps >= 1


def test_scripted_suite_passes_fixtures() -> None:
    tasks = load_tasks(TASKS)
    report = run_suite(tasks[:3])

    assert report.total == 3
    assert report.passed == 3, [task.error for task in report.tasks]
    assert report.pass_at_1 == 1.0


def test_failing_task_is_reported_not_raised(tmp_path: Path) -> None:
    task = CodingTask(
        id="bad-fix",
        title="坏修复",
        instruction="把 1 + 1 改成 3",
        files=(TaskFile(path="calc.py", content="def add(a, b):\n    return a + b\n"),),
        actions=(
            TaskAction(tool="read_file", arguments={"path": "calc.py"}),
            TaskAction(tool="write_file", arguments={
                "path": "calc.py",
                "content": "def add(a, b):\n    return a - b\n",
            }),
        ),
        verify_argv=("-c", "from calc import add; assert add(1, 1) == 2"),
    )

    result = run_task(task, keep_workspace=tmp_path / "workspace")

    assert result.passed is False
    assert result.error
    assert result.steps >= 1


def test_baseline_regression_is_detected() -> None:
    report = CodingEvalReport(mode="scripted", tasks=[
        TaskResult(id="fix-add", passed=True, steps=3, tokens=0, cost_usd=0.0, duration_ms=1.0),
        TaskResult(id="add-mul", passed=False, steps=3, tokens=0, cost_usd=0.0, duration_ms=1.0),
    ])
    baseline = {
        "total": 2,
        "passed": 2,
        "tasks": [
            {"id": "fix-add", "passed": True},
            {"id": "add-mul", "passed": True},
        ],
    }

    regressions = compare_with_baseline(report, baseline)

    assert any(item.startswith("pass@1:") for item in regressions)
    assert "task:add-mul" in regressions


def test_baseline_round_trip(tmp_path: Path) -> None:
    report = run_suite(load_tasks(TASKS)[:1])
    payload = report.as_dict()
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert compare_with_baseline(report, loaded) == []


def test_live_mode_uses_injected_provider() -> None:
    tasks = load_tasks(TASKS)[:1]

    report = run_suite(
        tasks,
        provider_factory=lambda task: _scripted_provider(task),
        mode="live",
    )

    payload = report.as_dict()
    assert report.mode == "live"
    assert payload["mode"] == "live"
    assert report.passed == 1


def test_live_settings_require_real_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = tmp_path / "empty.toml"
    config.write_text('default_provider = "openai"\n', encoding="utf-8")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("KRELCODE_API_KEY", raising=False)

    with pytest.raises(ValueError, match="API key"):
        resolve_live_settings(config_path=config, provider="openai")


def test_live_cli_without_key_exits_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = tmp_path / "empty.toml"
    config.write_text('default_provider = "openai"\n', encoding="utf-8")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("KRELCODE_API_KEY", raising=False)

    assert main(["--mode", "live", "--config", str(config)]) == 2


def test_live_settings_reject_missing_config(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="配置文件不存在"):
        resolve_live_settings(
            config_path=tmp_path / "missing.toml",
            provider="openai",
        )
