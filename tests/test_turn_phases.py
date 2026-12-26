"""Turn 阶段归属守护：`agent/turn` 只能按"装配 → 模型 → 工具 → 回填"组织。

`agent/turn` 曾被"防循环依赖"这条轴切成 9 个 `runtime_{state,view,ports,services,…}`
模块，导致读者无法回答"一次 turn 的某个阶段归谁"。现在改为按 turn 阶段归属，
并用本测试把两件事钉住：

1. **完整性**：`agent/turn/<phase>/` 下每个模块必须恰好登记在对应阶段里。目录与清单
   必须一致：放在 `tool/` 里却登记为 `replay`，或新增模块不登记，都会失败。
2. **只降不升的耦合基线**：跨阶段的 import 边记录在 `architecture/turn_phases.toml`
   的 `[edges]` 里。允许的边数只允许下降；想新增一条边，先问是不是模块拆错了，
   而不是抬高基线。

阶段语义（详见 ARCHITECTURE.md §22）：

    assemble  装配：上下文/提示词/预算/环境/契约预检
    model     模型：一次模型调用与其路由证据
    tool      工具：工具池、执行、审批、副作用、等待
    replay    回填：结果应用、中间件提交、验收、进度与停滞恢复
    entry     进程级入口：loop / runtime / query / steering，编排四个阶段
"""

from __future__ import annotations

import ast
import pathlib
import tomllib
from collections import Counter

PROJECT_ROOT = pathlib.Path(__file__).parent.parent
TURN_DIR = PROJECT_ROOT / "src" / "krelcode" / "decision" / "agent" / "turn"
MANIFEST = PROJECT_ROOT / "architecture" / "turn_phases.toml"


def _manifest() -> dict:
    return tomllib.loads(MANIFEST.read_text(encoding="utf-8"))


def _phase_owner() -> dict[str, str]:
    owner: dict[str, str] = {}
    for phase, body in _manifest().get("phases", {}).items():
        for module in body.get("modules", ()):
            owner[module] = phase
    return owner


PHASE_DIRS = ("assemble", "model", "tool", "replay", "entry")


def _turn_modules() -> dict[str, pathlib.Path]:
    """`<phase>/<module>.py` → 模块名到路径（模块名在本包内唯一）。"""
    modules: dict[str, pathlib.Path] = {}
    for phase in PHASE_DIRS:
        for path in sorted((TURN_DIR / phase).glob("*.py")):
            if path.name == "__init__.py":
                continue
            modules[path.stem] = path
    return modules


def _phase_dir_of(name: str) -> str | None:
    path = _turn_modules().get(name)
    return path.parent.name if path else None


def _cross_phase_edges(owner: dict[str, str]) -> Counter[str]:
    edges: Counter[str] = Counter()
    for name, path in _turn_modules().items():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            if node.level == 0 or not node.module:
                continue
            target = node.module.split(".")[-1]
            if target in owner and owner[target] != owner[name]:
                edges[f"{owner[name]} -> {owner[target]}"] += 1
    return edges


def test_every_turn_module_declares_exactly_one_phase() -> None:
    modules = set(_turn_modules())
    manifest = _manifest()
    declared: list[str] = []
    for body in manifest.get("phases", {}).values():
        declared.extend(body.get("modules", ()))
    duplicates = {name for name, count in Counter(declared).items() if count > 1}
    assert not duplicates, f"模块被登记到多个阶段: {sorted(duplicates)}"
    assert set(declared) == modules, {
        "未登记阶段（请在 architecture/turn_phases.toml 声明归属）": sorted(modules - set(declared)),
        "登记了不存在的模块": sorted(set(declared) - modules),
    }


def test_module_lives_in_its_declared_phase_directory() -> None:
    misplaced = {
        name: (_phase_dir_of(name), phase)
        for name, phase in _phase_owner().items()
        if _phase_dir_of(name) != phase
    }
    assert not misplaced, (
        "模块所在的阶段目录与清单登记不一致（移动文件或改登记）："
        f"{misplaced}")


def test_no_module_left_at_the_package_root() -> None:
    stray = sorted(
        path.name for path in TURN_DIR.glob("*.py")
        if path.name != "__init__.py")
    assert not stray, f"agent/turn 根目录只能有 __init__.py，其余按阶段归位: {stray}"


def test_phase_names_are_the_documented_four_plus_entry() -> None:
    assert set(_manifest().get("phases", {})) == {
        "assemble", "model", "tool", "replay", "entry",
    }


def test_cross_phase_edges_only_shrink() -> None:
    owner = _phase_owner()
    baseline = _manifest().get("edges", {})
    actual = _cross_phase_edges(owner)
    violations = {
        edge: (count, baseline.get(edge, 0))
        for edge, count in actual.items()
        if count > int(baseline.get(edge, 0))
    }
    assert not violations, (
        "新增了跨阶段依赖（先判断是否模块归属错了，再决定是否拆分）：\n"
        + "\n".join(
            f"  {edge}: {count} 处（基线 {limit}）"
            for edge, (count, limit) in sorted(violations.items())
        )
    )
    stale = sorted(set(baseline) - set(actual))
    assert not stale, f"基线里已消失的边请同步删除: {stale}"


def test_edge_baseline_documents_every_known_edge() -> None:
    owner = _phase_owner()
    actual = _cross_phase_edges(owner)
    baseline = _manifest().get("edges", {})
    assert set(baseline) == set(actual), {
        "新增且未登记": sorted(set(actual) - set(baseline)),
        "过期条目": sorted(set(baseline) - set(actual)),
    }


# -- Loop 编排器的结构预算 ---------------------------------------------------------------------
#
# `TurnLoopRunner.run()` 曾是 225 行的单一函数，把五个阶段、预算门、扩展点、恢复和
# 取消收敛全揉在一起；读者无法回答"这段属于哪个阶段"。现在 run() 只做循环与终止判定，
# 每个阶段一个具名方法，并用行数与调用关系把这件事钉住。

LOOP_RUNNER = TURN_DIR / "replay" / "loop_runner.py"
RUNNER_CLASS = "TurnLoopRunner"
RUN_MAX_LINES = 60
METHOD_MAX_LINES = 70
STAGE_CALLS = ("_step_prepare", "_step_model", "_step_act", "_verify")
PHASE_MECHANICS = (
    "_llm_turn",
    "_apply_tool_results",
    "_evaluate_acceptance",
)


def _class_methods() -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    tree = ast.parse(LOOP_RUNNER.read_text(encoding="utf-8"))
    runner = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == RUNNER_CLASS
    )
    return {
        node.name: node for node in runner.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def test_loop_runner_run_stays_an_orchestrator() -> None:
    run = _class_methods()["run"]
    lines = run.end_lineno - run.lineno + 1
    assert lines <= RUN_MAX_LINES, (
        f"{RUNNER_CLASS}.run() 已有 {lines} 行（上限 {RUN_MAX_LINES}）；"
        "新逻辑请放进对应的阶段方法")


def test_loop_runner_pipeline_stages_are_named_methods() -> None:
    methods = _class_methods()
    for name in STAGE_CALLS:
        assert name in methods, f"缺少阶段方法 {name}"


def test_loop_runner_run_delegates_phase_mechanics() -> None:
    run = _class_methods()["run"]
    called = {
        node.func.attr for node in ast.walk(run)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    leaked = sorted(called & set(PHASE_MECHANICS))
    assert not leaked, (
        f"{RUNNER_CLASS}.run() 直接调用了阶段机制 {leaked}；"
        "它只能编排 _step_* 方法")


def test_loop_runner_methods_stay_small() -> None:
    oversized = {
        name: node.end_lineno - node.lineno + 1
        for name, node in _class_methods().items()
        if node.end_lineno - node.lineno + 1 > METHOD_MAX_LINES
    }
    assert not oversized, (
        f"以下方法超过 {METHOD_MAX_LINES} 行，请按阶段再拆：{oversized}")
