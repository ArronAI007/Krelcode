"""Deterministic tool-profile evaluation.

This suite measures the trade-off between the model-visible tool surface and
the ability to execute tasks that need deferred capabilities. It reuses the
coding-eval fixtures and scripted provider: the provider emits the expected
tool sequence, so a missing profile capability shows up as an unknown/error
tool result rather than being hidden by model variability.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence, cast

from krelcode.decision.agent.turn.tool.tool_pool import TurnToolPool
from krelcode.scheduling.bootstrap.composition.tools import default_tools
from krelcode.execution.browser.runtime import BrowserOptions, BrowserRuntime
from krelcode.contracts.tool import Tool
from krelcode.core.tokens import estimate_text_tokens
from krelcode.state.session.media_memory_tool import MediaMemoryIngestTool
from krelcode.state.session.memory_tool import MemorySearchTool
from krelcode.execution.skills.action_tools import build_skill_runtime_tools
from krelcode.scheduling.subagent.action_tools import build_subagent_runtime_tools
from krelcode.execution.tools.builtin.database_migration import MigrationOptions
from krelcode.execution.tools.builtin.notebook import NotebookOptions
from krelcode.execution.tools.catalog_profiles import ToolProfileSelection
from krelcode.execution.tools.catalog_tool import AssetCatalogTool
from krelcode.execution.tools.registry import ToolRegistry
from krelcode.decision.llm.base import LLMProvider
from krelcode.decision.llm.registry import create_provider
from krelcode.execution.web.tools import WebFetchTool, WebSearchTool
from .coding_eval import (
    CodingTask,
    ProviderFactory,
    TaskAction,
    TaskFile,
    TaskResult,
    resolve_live_settings,
    run_suite,
)

DEFAULT_PROFILES = (
    "minimal",
    "standard",
    "standard+code-intelligence",
    "full",
)


@dataclass(frozen=True)
class ProfileReport:
    profile: str
    mode: str
    selected_tools: int
    schema_tokens: int
    passed: int
    total: int
    tool_calls: int
    tool_selection_errors: int
    tool_errors: int
    tasks: tuple[TaskResult, ...]

    def as_dict(self) -> dict[str, object]:
        return {
            "profile": self.profile,
            "mode": self.mode,
            "selected_tools": self.selected_tools,
            "schema_tokens": self.schema_tokens,
            "passed": self.passed,
            "total": self.total,
            "pass_at_1": round(self.passed / self.total, 4)
            if self.total else 0.0,
            "tool_calls": self.tool_calls,
            "tool_selection_errors": self.tool_selection_errors,
            "tool_errors": self.tool_errors,
            "tasks": [task.as_dict() for task in self.tasks],
        }


def _all_tools() -> list[Tool]:
    browser = BrowserRuntime.from_options(BrowserOptions())
    notebook = NotebookOptions()
    migration = MigrationOptions()
    tools: list[Tool] = [
        *default_tools(
            browser_runtime=browser,
            notebook_options=notebook,
            migration_options=migration,
        ),
        MemorySearchTool(lambda: None),
        MediaMemoryIngestTool(cast(Any, object())),
        AssetCatalogTool(cast(Any, object())),
        *build_subagent_runtime_tools(cast(Any, object())),
        *build_skill_runtime_tools(cast(Any, object())),
        WebFetchTool(cast(Any, object())),
        WebSearchTool(cast(Any, object())),
    ]
    unique: dict[str, Tool] = {}
    for tool in tools:
        name = str(getattr(tool, "name", ""))
        if name and name not in unique:
            unique[name] = tool
    return list(unique.values())


def parse_profile_spec(spec: str) -> tuple[str, tuple[str, ...]]:
    """解析 `profile[+pack...]` 形式的选择器。

    `standard` 只预加载 CORE_TOOLS + 标准附加项；code-intelligence 类能力
    （glob / repo_map / find_refs / check_syntax）必须靠 pack 显式开或由模型
    经 tool_search 发现，因此基准需要能表达 `standard+code-intelligence`。
    """
    profile, _, packs = str(spec).partition("+")
    pack_names = tuple(name for name in packs.split("+") if name)
    return profile or "standard", pack_names


def build_profile_registry(profile: str, packs: Sequence[str] = ()) -> ToolRegistry:
    parsed_profile, spec_packs = parse_profile_spec(profile)
    selection = ToolProfileSelection(
        profile=parsed_profile,
        packs=tuple(packs) or spec_packs,
        include=(),
        exclude=(),
    )
    names = selection.selected_names()
    tools = _all_tools()
    if names is not None:
        tools = [tool for tool in tools if tool.name in names]
    return ToolRegistry(tools)


def _selection_tasks() -> list[CodingTask]:
    files = (TaskFile(path="module.py", content="def target():\n    return 1\n"),)
    return [
        CodingTask(
            id="select-find-refs",
            title="Select find_refs",
            instruction="Find the target symbol.",
            files=files,
            actions=(TaskAction("find_refs", {"symbol": "target"}),),
            verify_argv=("-c", "pass"),
        ),
        CodingTask(
            id="select-repo-map",
            title="Select repo_map",
            instruction="Inspect the repository map.",
            files=files,
            actions=(TaskAction("repo_map", {}),),
            verify_argv=("-c", "pass"),
        ),
        CodingTask(
            id="select-check-syntax",
            title="Select check_syntax",
            instruction="Check the module syntax.",
            files=files,
            actions=(TaskAction("check_syntax", {"path": "module.py"}),),
            verify_argv=("-c", "pass"),
        ),
    ]


def _schema_tokens(registry: ToolRegistry) -> int:
    pool = TurnToolPool(
        registry,
        initial_tools=frozenset(registry.names()),
    )
    specs = [spec.as_tool_spec() for spec in pool.prompt_specs()]
    rendered = json.dumps(specs, ensure_ascii=False, separators=(",", ":"))
    return estimate_text_tokens(rendered)


def evaluate_profile(
    profile: str,
    tasks: Sequence[CodingTask] | None = None,
    *,
    provider_factory: ProviderFactory | None = None,
    mode: str = "scripted",
) -> ProfileReport:
    selected_tasks = list(tasks if tasks is not None else _selection_tasks())
    registry = build_profile_registry(profile)
    report = run_suite(
        selected_tasks,
        provider_factory=provider_factory,
        mode=mode,
        tools_factory=lambda _task: registry,
    )
    passed = sum(
        1 for task in report.tasks
        if task.passed
        and task.tool_selection_errors == 0
        and task.tool_errors == 0
    )
    return ProfileReport(
        profile=profile,
        mode=mode,
        selected_tools=len(registry.names()),
        schema_tokens=_schema_tokens(registry),
        passed=passed,
        total=report.total,
        tool_calls=sum(task.tool_calls for task in report.tasks),
        tool_selection_errors=sum(
            task.tool_selection_errors for task in report.tasks),
        tool_errors=sum(task.tool_errors for task in report.tasks),
        tasks=tuple(report.tasks),
    )


def evaluate_profiles(
    profiles: Sequence[str] = DEFAULT_PROFILES,
    *,
    tasks: Sequence[CodingTask] | None = None,
    provider_factory: ProviderFactory | None = None,
    mode: str = "scripted",
) -> list[ProfileReport]:
    return [
        evaluate_profile(
            profile,
            tasks,
            provider_factory=provider_factory,
            mode=mode,
        )
        for profile in profiles
    ]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m krelcode.scheduling.benchmarks.tool_selection_eval",
        description="Compare tool profiles by capability coverage and schema cost.",
    )
    parser.add_argument("--profile", action="append", default=[])
    parser.add_argument("--mode", choices=("scripted", "live"), default="scripted")
    parser.add_argument("--config", default=None)
    parser.add_argument("--provider", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--api-key", default=None)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--report", default=None)
    parser.add_argument("--require-profile", action="append", default=[])
    args = parser.parse_args(list(argv) if argv is not None else None)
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
        except Exception as exc:  # noqa: BLE001
            print(f"live tool profile eval 配置错误: {exc}", file=sys.stderr)
            return 2

        def provider_factory(_task: CodingTask) -> LLMProvider:
            return create_provider(settings)

    profiles = tuple(args.profile or DEFAULT_PROFILES)
    reports = evaluate_profiles(
        profiles, provider_factory=provider_factory, mode=args.mode)
    payload = {
        "mode": args.mode,
        "profiles": [report.as_dict() for report in reports],
    }
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for report in reports:
            print(
                f"{report.profile} ({report.mode}): tools={report.selected_tools} "
                f"schema_tokens={report.schema_tokens} "
                f"pass={report.passed}/{report.total} "
                f"selection_errors={report.tool_selection_errors} "
                f"tool_errors={report.tool_errors}"
            )
    required = set(
        args.require_profile or ("standard+code-intelligence", "full"))
    failed = [
        report.profile for report in reports
        if report.profile in required
        and (
            report.passed < report.total
            or report.tool_selection_errors
            or report.tool_errors
        )
    ]
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
