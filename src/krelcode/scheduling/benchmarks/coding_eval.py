"""Repository-level coding evaluation (G2).

The suite is deliberately small, offline and deterministic in ``scripted`` mode:
it replays a known-good action sequence through the production turn loop, so a
regression in tools, approval, context or replay shows up as a failed task.
``run_suite`` also accepts a provider factory, so the same fixtures and
verification can be used for live-model runs without changing the report.

Report fields are content-light: ids, pass/fail, steps, tokens, cost and a
bounded error detail. Prompt bodies and file contents never enter the report.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import tempfile
import time
import tomllib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Sequence

from krelcode.decision.agent.prompts import build_system_prompt
from krelcode.config import load_config_layers
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.core.events import EventBus, StepStarted, ToolCallCompleted, ToolCallStarted, UsageUpdated
from krelcode.core.messages import Message, ToolCall
from krelcode.decision.llm.base import LLMProvider
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.decision.llm.registry import API_KEY_ENV, ProviderSettings, create_provider, resolve_settings
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.sandbox import ExecutionSandbox
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.builtin.edit_file import EditFileTool
from krelcode.execution.tools.builtin.glob import GlobTool
from krelcode.execution.tools.builtin.grep import GrepTool
from krelcode.execution.tools.builtin.read_file import ReadFileTool
from krelcode.execution.tools.builtin.run_command import RunCommandTool
from krelcode.execution.tools.builtin.write_file import WriteFileTool
from krelcode.execution.tools.registry import ToolRegistry

SUITE_VERSION = 1
DEFAULT_TASKS = Path(__file__).resolve().parents[4] / "benchmarks" / "coding_tasks.toml"
VERIFY_TIMEOUT_SECONDS = 30.0

ProviderFactory = Callable[["CodingTask"], LLMProvider]


@dataclass(frozen=True)
class TaskFile:
    path: str
    content: str


@dataclass(frozen=True)
class TaskAction:
    tool: str
    arguments: Mapping[str, object]


@dataclass(frozen=True)
class CodingTask:
    id: str
    title: str
    instruction: str
    files: tuple[TaskFile, ...]
    actions: tuple[TaskAction, ...]
    verify_argv: tuple[str, ...]
    max_steps: int = 6


@dataclass(frozen=True)
class TaskResult:
    id: str
    passed: bool
    steps: int
    tokens: int
    cost_usd: float
    duration_ms: float
    error: str = ""
    tool_calls: int = 0
    tool_selection_errors: int = 0
    tool_errors: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "passed": self.passed,
            "steps": self.steps,
            "tokens": self.tokens,
            "cost_usd": self.cost_usd,
            "duration_ms": self.duration_ms,
            "error": self.error,
            "tool_calls": self.tool_calls,
            "tool_selection_errors": self.tool_selection_errors,
            "tool_errors": self.tool_errors,
        }


@dataclass
class CodingEvalReport:
    mode: str
    tasks: list[TaskResult] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.tasks)

    @property
    def passed(self) -> int:
        return sum(1 for task in self.tasks if task.passed)

    @property
    def pass_at_1(self) -> float:
        return self.passed / self.total if self.total else 0.0

    def as_dict(self) -> dict[str, object]:
        return {
            "suite_version": SUITE_VERSION,
            "mode": self.mode,
            "total": self.total,
            "passed": self.passed,
            "pass_at_1": round(self.pass_at_1, 4),
            "steps": sum(task.steps for task in self.tasks),
            "tokens": sum(task.tokens for task in self.tasks),
            "cost_usd": round(sum(task.cost_usd for task in self.tasks), 6),
            "tool_calls": sum(task.tool_calls for task in self.tasks),
            "tool_selection_errors": sum(
                task.tool_selection_errors for task in self.tasks),
            "tool_errors": sum(task.tool_errors for task in self.tasks),
            "tasks": [task.as_dict() for task in self.tasks],
        }


def load_tasks(path: Path | str = DEFAULT_TASKS) -> list[CodingTask]:
    raw = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    if raw.get("version") != SUITE_VERSION:
        raise ValueError(f"不支持的评测任务集版本: {raw.get('version')!r}")
    entries = raw.get("task")
    if not isinstance(entries, list) or not entries:
        raise ValueError("任务集为空或缺少 [[task]]")
    tasks: list[CodingTask] = []
    seen: set[str] = set()
    for entry in entries:
        task_id = str(entry.get("id") or "").strip()
        if not task_id or task_id in seen:
            raise ValueError(f"任务 id 缺失或重复: {task_id!r}")
        seen.add(task_id)
        files = tuple(
            TaskFile(path=str(item["path"]), content=str(item["content"]))
            for item in entry.get("files", ())
        )
        actions = tuple(
            TaskAction(tool=str(item["tool"]), arguments=dict(item.get("arguments") or {}))
            for item in entry.get("actions", ())
        )
        verify = entry.get("verify") or {}
        argv = tuple(str(item) for item in verify.get("argv", ()))
        if not files or not argv:
            raise ValueError(f"{task_id} 缺少 files 或 verify.argv")
        tasks.append(CodingTask(
            id=task_id,
            title=str(entry.get("title") or task_id),
            instruction=str(entry.get("instruction") or ""),
            files=files,
            actions=actions,
            verify_argv=argv,
            max_steps=max(1, int(entry.get("max_steps") or 6)),
        ))
    return tasks


def _scripted_provider(task: CodingTask) -> LLMProvider:
    scripted: list[str | Message] = [
        Message.assistant(tool_calls=[ToolCall(
            f"{task.id}-{index}", action.tool, dict(action.arguments))])
        for index, action in enumerate(task.actions)
    ]
    scripted.append("完成。")
    return MockProvider(scripted=scripted)


def _workspace_tools() -> ToolRegistry:
    return ToolRegistry([
        ReadFileTool(),
        WriteFileTool(),
        EditFileTool(),
        RunCommandTool(),
        GrepTool(),
        GlobTool(),
    ])


def _verify(task: CodingTask, workspace: Path) -> tuple[bool, str]:
    try:
        completed = subprocess.run(
            [sys.executable, *task.verify_argv],
            cwd=workspace,
            text=True,
            errors="replace",
            capture_output=True,
            timeout=VERIFY_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return False, "verify-timeout"
    if completed.returncode == 0:
        return True, ""
    detail = (completed.stderr or completed.stdout or "").strip().splitlines()
    return False, (detail[-1][:300] if detail else f"exit {completed.returncode}")


def _selection_errors(
    expected: Sequence[str],
    actual: Sequence[str],
) -> int:
    expected_counts = Counter(expected)
    actual_counts = Counter(actual)
    missing = sum((expected_counts - actual_counts).values())
    extra = sum((actual_counts - expected_counts).values())
    return missing + extra


def run_task(
    task: CodingTask,
    *,
    provider_factory: ProviderFactory | None = None,
    keep_workspace: Path | None = None,
    tools: ToolRegistry | None = None,
) -> TaskResult:
    started = time.monotonic()
    workspace_context: tempfile.TemporaryDirectory[str] | None = None
    if keep_workspace is None:
        workspace_context = tempfile.TemporaryDirectory(
            prefix=f"krelcode-eval-{task.id}-")
        workspace = Path(workspace_context.name)
    else:
        workspace = Path(keep_workspace)
    try:
        workspace.mkdir(parents=True, exist_ok=True)
        for item in task.files:
            target = workspace / item.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(item.content, encoding="utf-8")

        provider = (
            provider_factory(task) if provider_factory is not None
            else _scripted_provider(task)
        )
        events: list[object] = []
        bus = EventBus()
        bus.subscribe(events.append)
        loop = AgentLoop(
            llm=provider,
            registry=tools or _workspace_tools(),
            tool_context=ToolContext(
                workspace_root=workspace,
                sandbox=ExecutionSandbox(workspace, backend="static"),
            ),
            policy=AllowAllPolicy(),
            bus=bus,
            system_prompt=build_system_prompt(),
            max_steps=task.max_steps,
        )
        if tools is not None:
            loop.tool_profile = frozenset(tools.names())
        error = ""
        try:
            asyncio.run(loop.run(task.instruction))
        except Exception as exc:  # noqa: BLE001 - 失败要进入报告而不是中断套件
            error = f"{type(exc).__name__}: {str(exc)[:200]}"

        passed, verify_error = _verify(task, workspace)
        if error:
            passed = False
        steps = sum(1 for event in events if isinstance(event, StepStarted))
        started_tools = [
            event.tool_call.name for event in events
            if isinstance(event, ToolCallStarted)
        ]
        expected_tools = [action.tool for action in task.actions]
        selection_errors = _selection_errors(expected_tools, started_tools)
        tool_errors = sum(
            1 for event in events
            if isinstance(event, ToolCallCompleted) and event.is_error)
        tokens, cost = _usage(events)
        return TaskResult(
            id=task.id,
            passed=passed,
            steps=steps,
            tokens=tokens,
            cost_usd=cost,
            duration_ms=round((time.monotonic() - started) * 1000, 1),
            error=error or verify_error,
            tool_calls=len(started_tools),
            tool_selection_errors=selection_errors,
            tool_errors=tool_errors,
        )
    finally:
        if workspace_context is not None:
            workspace_context.cleanup()


def _usage(events: Sequence[object]) -> tuple[int, float]:
    tokens = 0
    cost = 0.0
    for event in events:
        if not isinstance(event, UsageUpdated):
            continue
        usage = event.usage
        raw_tokens = usage.get("total_tokens") or usage.get("tokens") or 0
        if isinstance(raw_tokens, (int, float)):
            tokens = max(tokens, int(raw_tokens))
        raw_cost = usage.get("cost_usd") or 0
        if isinstance(raw_cost, (int, float)):
            cost = max(cost, float(raw_cost))
    return tokens, cost


def run_suite(
    tasks: Sequence[CodingTask],
    *,
    provider_factory: ProviderFactory | None = None,
    mode: str = "scripted",
    tools_factory: Callable[[CodingTask], ToolRegistry] | None = None,
) -> CodingEvalReport:
    report = CodingEvalReport(mode=mode)
    for task in tasks:
        report.tasks.append(run_task(
            task,
            provider_factory=provider_factory,
            tools=(tools_factory(task) if tools_factory is not None else None),
        ))
    return report


def _as_int(value: object) -> int:
    if isinstance(value, (int, float, str)):
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0
    return 0


def compare_with_baseline(
    report: CodingEvalReport,
    baseline: Mapping[str, object],
) -> list[str]:
    """Return regression identifiers; empty means no regression."""
    regressions: list[str] = []
    baseline_passed = _as_int(baseline.get("passed"))
    baseline_total = _as_int(baseline.get("total"))
    if report.total != baseline_total:
        regressions.append(f"suite-size:{baseline_total}->{report.total}")
    if report.passed < baseline_passed:
        regressions.append(f"pass@1:{baseline_passed}->{report.passed}")
    raw_tasks = baseline.get("tasks")
    previous = {
        str(item.get("id")): bool(item.get("passed"))
        for item in (raw_tasks if isinstance(raw_tasks, list) else ())
        if isinstance(item, Mapping)
    }
    for task in report.tasks:
        if previous.get(task.id) and not task.passed:
            regressions.append(f"task:{task.id}")
    return regressions


def resolve_live_settings(
    *,
    config_path: Path | str | None = None,
    provider: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> ProviderSettings:
    """Resolve a real provider for live coding eval, rejecting mock/no-key.

    Defaults to ``benchmarks/deepseek-live.toml`` when no config is given so
    ``--mode live`` reproduces the nightly provider profile.
    """
    explicit = (
        Path(config_path) if config_path
        else Path(__file__).resolve().parents[4] / "benchmarks" / "deepseek-live.toml"
    )
    if not explicit.is_file():
        raise ValueError(f"live 配置文件不存在: {explicit}")
    bundle = load_config_layers(explicit_path=explicit)
    settings = resolve_settings(
        provider=provider,
        model=model,
        base_url=base_url,
        api_key=api_key,
        config=bundle.data,
    )
    if settings.provider == "mock":
        raise ValueError("live coding eval 需要真实 provider；mock 只能用于离线")
    if not settings.api_key:
        env_name = API_KEY_ENV.get(settings.provider) or "provider 配置"
        raise ValueError(
            f"live coding eval 缺少 {settings.provider} API key；"
            f"请在 {explicit} 或 {env_name} 中配置"
        )
    return settings


def _render(report: CodingEvalReport, regressions: Sequence[str]) -> str:
    lines = [
        f"coding eval ({report.mode}): pass@1 "
        f"{report.passed}/{report.total} = {report.pass_at_1:.0%}",
        f"steps={sum(t.steps for t in report.tasks)} "
        f"tools={sum(t.tool_calls for t in report.tasks)} "
        f"selection_errors={sum(t.tool_selection_errors for t in report.tasks)} "
        f"tokens={sum(t.tokens for t in report.tasks)} "
        f"cost=${sum(t.cost_usd for t in report.tasks):.6f}",
    ]
    for task in report.tasks:
        mark = "PASS" if task.passed else "FAIL"
        detail = f" — {task.error}" if task.error else ""
        lines.append(f"  [{mark}] {task.id} steps={task.steps}{detail}")
    if regressions:
        lines.append("REGRESSION: " + ", ".join(regressions))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m krelcode.scheduling.benchmarks.coding_eval",
        description="Run the offline repository-level coding evaluation.",
    )
    parser.add_argument("--tasks", default=str(DEFAULT_TASKS))
    parser.add_argument("--task", action="append", default=[])
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--report", default=None,
                        help="把 JSON 报告写到指定路径")
    parser.add_argument("--baseline", default=None)
    parser.add_argument("--write-baseline", default=None)
    parser.add_argument("--mode", choices=("scripted", "live"), default="scripted")
    parser.add_argument("--config", default=None,
                        help="live 模式的 provider 配置（默认 benchmarks/deepseek-live.toml）")
    parser.add_argument("--provider", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--api-key", default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)

    tasks = load_tasks(args.tasks)
    if args.task:
        wanted = set(args.task)
        tasks = [task for task in tasks if task.id in wanted]
        if not tasks:
            parser.error(f"没有匹配的任务: {sorted(wanted)}")

    provider_factory: ProviderFactory | None = None
    if args.mode == "live":
        try:
            settings = resolve_live_settings(
                config_path=args.config,
                provider=args.provider,
                model=args.model,
                base_url=args.base_url,
                api_key=args.api_key,
            )
        except Exception as exc:  # noqa: BLE001 - 配置错误必须给出可读提示
            print(f"live coding eval 配置错误: {exc}", file=sys.stderr)
            return 2

        def provider_factory(_task: CodingTask) -> LLMProvider:
            return create_provider(settings)

    report = run_suite(
        tasks, provider_factory=provider_factory, mode=args.mode)
    payload = report.as_dict()
    regressions: list[str] = []
    if args.baseline:
        baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
        regressions = compare_with_baseline(report, baseline)
        payload["regressions"] = regressions
    if args.write_baseline:
        Path(args.write_baseline).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    if args.report:
        Path(args.report).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(_render(report, regressions))
    return 1 if (report.passed < report.total or regressions) else 0


if __name__ == "__main__":
    raise SystemExit(main())
