"""Offline interaction-latency benchmark.

Measures the *harness* cost a user pays before/without model latency:

- ``fast_path_ms``: cold subprocess import of ``krelcode.scheduling.entrypoints.cli``
  (the ``--version`` fast path);
- ``app_facade_import_ms``: cold subprocess import of the ``krelcode.app``
  compatibility facade (currently re-exports the whole composition graph);
- ``full_cli_import_ms``: cold subprocess import of ``krelcode.scheduling.bootstrap.main``
  (the conversation composition path);
- ``turn_ms``: one scripted ``AgentLoop.run_turn`` (prepare → model → replay);
- ``command_ms``: one slash-command round trip (``/help``);
- ``runtime_task_persist_ms`` / ``runtime_task_ephemeral_ms``: submit + wait one
  trivial ``LocalTaskRuntime`` task under ``balanced`` vs ``ephemeral``;
- ``loaded_modules``: number of ``krelcode`` modules imported by the full CLI path;
- ``default_tool_count``: number of tools preloaded by the ``standard`` profile;
- ``default_prompt_tokens``: estimated tokens of the default system prompt.

The report is content-light: metric names, milliseconds and counts only — no
prompt bodies, file contents or paths. ``--gate`` fails closed when a latency
metric exceeds ``baseline * ratio``, when a baseline metric is missing, or when
the default tool surface grows beyond ``max_default_tools``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence

from krelcode.decision.agent.prompts import build_system_prompt
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.core.tokens import estimate_text_tokens
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.state.session.controller import SessionController
from krelcode.execution.tools.catalog_profiles import CORE_TOOLS, ToolProfileSelection
from krelcode.execution.tools.registry import ToolRegistry

SUITE_VERSION = 1
DEFAULT_BASELINE = (
    Path(__file__).resolve().parents[4]
    / "benchmarks" / "baselines" / "interaction_latency.json"
)
LATENCY_KEYS = (
    "fast_path_ms", "app_facade_import_ms", "full_cli_import_ms",
    "turn_ms", "command_ms",
    "runtime_task_persist_ms", "runtime_task_ephemeral_ms",
)
RATIO_KEYS = ("default_prompt_tokens", "loaded_modules")
#: Backwards-compatible alias for callers that imported the old name.
TOKEN_KEYS = RATIO_KEYS
DEFAULT_MAX_RATIO = 2.0
DEFAULT_MAX_DEFAULT_TOOLS = 8

MetricValue = float | int
Sampler = Callable[[], float]


def _median(samples: Sequence[float]) -> float:
    return float(statistics.median(samples)) if samples else 0.0


def _make_loop(root: Path) -> tuple[AgentLoop, SessionController]:
    loop = AgentLoop(
        llm=MockProvider(scripted=["ok"]),
        registry=ToolRegistry(),
        tool_context=ToolContext(workspace_root=root, sandbox_enabled=False),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    return loop, SessionController(loop)


def _measure_turn_once() -> float:
    with tempfile.TemporaryDirectory() as raw:
        loop, _ = _make_loop(Path(raw))
        started = time.perf_counter()
        asyncio.run(loop.run_turn("ping"))
        return (time.perf_counter() - started) * 1000.0


def _measure_command_once() -> float:
    with tempfile.TemporaryDirectory() as raw:
        _, controller = _make_loop(Path(raw))
        started = time.perf_counter()
        asyncio.run(controller.execute_command("/help"))
        return (time.perf_counter() - started) * 1000.0


def _run_python(code: str, *, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    repo_root = Path(__file__).resolve().parents[4]
    env = dict(os.environ)
    src = str(repo_root / "src")
    env["PYTHONPATH"] = (
        f"{src}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        errors="replace",
        env=env,
        timeout=timeout,
    )


def _measure_module_import_once(module: str) -> float:
    started = time.perf_counter()
    completed = _run_python(f"import {module}")
    elapsed = (time.perf_counter() - started) * 1000.0
    if completed.returncode != 0:
        raise RuntimeError(
            f"{module} import failed: {completed.stderr.strip()[:200]}")
    return elapsed


def _measure_runtime_task_once(profile: str) -> float:
    code = (
        "import asyncio, tempfile, time\n"
        "from pathlib import Path\n"
        "from krelcode.contracts.application import ApplicationRequestFactory\n"
        "from krelcode.contracts.runtime_task import RuntimeTask\n"
        "from krelcode.scheduling.runtime.execution import LocalTaskRuntime\n"
        "class Done:\n"
        "    async def execute(self, task):\n"
        "        return 'ok'\n"
        "async def main():\n"
        "    with tempfile.TemporaryDirectory() as raw:\n"
        "        root = Path(raw)\n"
        "        runtime = LocalTaskRuntime(\n"
        "            state_path=root / 'tasks.json',\n"
        "            state_directory=root / 'tasks',\n"
        f"            durability_profile={profile!r},\n"
        "        )\n"
        "        task = RuntimeTask(\n"
        "            turn_id='latency', message='ping',\n"
        "            application=ApplicationRequestFactory.from_input_source(\n"
        "                'headless', goal='ping'),\n"
        "        )\n"
        "        started = time.perf_counter()\n"
        "        handle = runtime.submit(task, Done())\n"
        "        await handle.wait()\n"
        "        elapsed = (time.perf_counter() - started) * 1000.0\n"
        "        await runtime.close()\n"
        "        return elapsed\n"
        "print(round(asyncio.run(main()), 3))\n"
    )
    completed = _run_python(code)
    if completed.returncode != 0:
        raise RuntimeError(
            f"runtime_task({profile}) probe failed: "
            f"{completed.stderr.strip()[:200]}")
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    return float(lines[-1].strip()) if lines else 0.0


def _measure_task_persist_once() -> float:
    return _measure_runtime_task_once("balanced")


def _measure_task_ephemeral_once() -> float:
    return _measure_runtime_task_once("ephemeral")


def _measure_loaded_modules_once() -> float:
    code = (
        "import sys; import krelcode.scheduling.bootstrap.main; "
        "print(sum(1 for name in sys.modules if name.startswith('krelcode')))"
    )
    completed = _run_python(code)
    if completed.returncode != 0:
        raise RuntimeError(
            "loaded_modules probe failed: "
            f"{completed.stderr.strip()[:200]}")
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    return float(lines[-1].strip()) if lines else 0.0


def _measure_fast_path_once() -> float:
    return _measure_module_import_once("krelcode.scheduling.entrypoints.cli")


def _measure_app_facade_once() -> float:
    return _measure_module_import_once("krelcode.app")


def _measure_full_cli_once() -> float:
    return _measure_module_import_once("krelcode.scheduling.bootstrap.main")


def default_tool_names() -> frozenset[str]:
    selection = ToolProfileSelection(
        profile="standard", packs=(), include=(), exclude=())
    names = selection.selected_names()
    return CORE_TOOLS if names is None else names


def collect_metrics(
    *,
    samples: int = 3,
    import_samples: int = 1,
    warmup: bool = True,
    fast_path_sampler: Sampler = _measure_fast_path_once,
    app_facade_sampler: Sampler = _measure_app_facade_once,
    full_cli_sampler: Sampler = _measure_full_cli_once,
    turn_sampler: Sampler = _measure_turn_once,
    command_sampler: Sampler = _measure_command_once,
    task_persist_sampler: Sampler = _measure_task_persist_once,
    task_ephemeral_sampler: Sampler = _measure_task_ephemeral_once,
    loaded_modules_sampler: Sampler = _measure_loaded_modules_once,
) -> dict[str, MetricValue]:
    import_count = max(1, int(import_samples))
    turn_samples = max(1, int(samples))
    if warmup:
        # 首次调用含一次性惰性导入/缓存预热，不计入门槛样本。
        turn_sampler()
        command_sampler()
    return {
        "fast_path_ms": round(_median(
            [fast_path_sampler() for _ in range(import_count)]), 3),
        "app_facade_import_ms": round(_median(
            [app_facade_sampler() for _ in range(import_count)]), 3),
        "full_cli_import_ms": round(_median(
            [full_cli_sampler() for _ in range(import_count)]), 3),
        "turn_ms": round(_median(
            [turn_sampler() for _ in range(turn_samples)]), 3),
        "command_ms": round(_median(
            [command_sampler() for _ in range(turn_samples)]), 3),
        "runtime_task_persist_ms": round(_median(
            [task_persist_sampler() for _ in range(turn_samples)]), 3),
        "runtime_task_ephemeral_ms": round(_median(
            [task_ephemeral_sampler() for _ in range(turn_samples)]), 3),
        "loaded_modules": int(round(_median(
            [loaded_modules_sampler() for _ in range(import_count)]))),
        "default_tool_count": len(default_tool_names()),
        "default_prompt_tokens": int(
            estimate_text_tokens(build_system_prompt())),
    }


@dataclass(frozen=True)
class GateResult:
    ok: bool
    violations: tuple[str, ...]


def evaluate_gate(
    metrics: Mapping[str, MetricValue],
    baseline: Mapping[str, object],
    *,
    max_ratio: float | None = None,
) -> GateResult:
    """Fail closed when metrics regress past the accepted baseline envelope."""
    raw_ratio = (
        max_ratio if max_ratio is not None
        else baseline.get("max_ratio", DEFAULT_MAX_RATIO)
    )
    ratio = (
        float(raw_ratio)
        if isinstance(raw_ratio, (int, float)) else DEFAULT_MAX_RATIO
    )
    if ratio <= 0:
        ratio = DEFAULT_MAX_RATIO
    base_metrics = baseline.get("metrics")
    if not isinstance(base_metrics, Mapping):
        return GateResult(ok=False, violations=("baseline: metrics missing",))
    violations: list[str] = []
    for key in (*LATENCY_KEYS, *RATIO_KEYS):
        if key not in metrics:
            violations.append(f"{key}: missing measured metric")
            continue
        if key not in base_metrics:
            violations.append(f"{key}: missing baseline metric")
            continue
        raw_baseline = base_metrics[key]
        if not isinstance(raw_baseline, (int, float)):
            violations.append(f"{key}: non-numeric baseline metric")
            continue
        limit = float(raw_baseline) * ratio
        measured = float(metrics[key])
        if measured > limit:
            violations.append(
                f"{key}: {measured:.3f} > {limit:.3f} (baseline {base_metrics[key]} × {ratio:g})")
    max_tools = baseline.get("max_default_tools")
    if isinstance(max_tools, int) and not isinstance(max_tools, bool):
        count = int(metrics.get("default_tool_count", 0))
        if count > max_tools:
            violations.append(
                f"default_tool_count: {count} > max_default_tools {max_tools}")
    return GateResult(ok=not violations, violations=tuple(violations))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m krelcode.scheduling.benchmarks.interaction_latency",
        description="Offline interaction-latency benchmark (content-light).",
    )
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--import-samples", type=int, default=1)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--gate", default=None,
                        help="基线 JSON 路径；超限或缺失指标即失败（fail closed）")
    parser.add_argument("--max-ratio", type=float, default=None)
    parser.add_argument("--save-baseline", default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)

    metrics = collect_metrics(
        samples=args.samples, import_samples=args.import_samples)
    baseline_path = Path(args.gate) if args.gate else None
    baseline: dict[str, object] | None = None
    if baseline_path is not None:
        try:
            loaded = json.loads(baseline_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"latency gate 读取失败: {exc}", file=sys.stderr)
            return 1
        baseline = dict(loaded) if isinstance(loaded, Mapping) else None
        if baseline is None:
            print("latency gate 失败: 基线不是 JSON 对象", file=sys.stderr)
            return 1

    report: dict[str, object] = {
        "version": SUITE_VERSION,
        "metrics": metrics,
        "max_default_tools": len(CORE_TOOLS),
        "max_ratio": (
            args.max_ratio if args.max_ratio is not None else DEFAULT_MAX_RATIO
        ),
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    else:
        for key, value in metrics.items():
            print(f"{key}: {value}")

    if args.save_baseline:
        target = Path(args.save_baseline)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": SUITE_VERSION,
            "metrics": {k: metrics[k] for k in (*LATENCY_KEYS, *RATIO_KEYS)},
            "max_default_tools": len(CORE_TOOLS),
            "max_ratio": report["max_ratio"],
        }
        target.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")

    if baseline is not None:
        result = evaluate_gate(metrics, baseline, max_ratio=args.max_ratio)
        if not result.ok:
            for violation in result.violations:
                print(f"latency gate 失败: {violation}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
