"""Turn 阶段归属守护：`agent/turn` 只能按"装配 → 模型 → 工具 → 回填"组织。

`agent/turn` 曾被"防循环依赖"这条轴切成 9 个 `runtime_{state,view,ports,services,…}`
模块，导致读者无法回答"一次 turn 的某个阶段归谁"。现在改为按 turn 阶段归属，
并用本测试把两件事钉住：

1. **完整性**：`agent/turn` 下每个模块必须恰好登记在一个阶段里。新增模块必须显式
   声明它属于哪个阶段，否则失败——这样"无主的工具性模块"不会再悄悄长出来。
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
TURN_DIR = PROJECT_ROOT / "src" / "krelcode" / "agent" / "turn"
MANIFEST = PROJECT_ROOT / "architecture" / "turn_phases.toml"


def _manifest() -> dict:
    return tomllib.loads(MANIFEST.read_text(encoding="utf-8"))


def _phase_owner() -> dict[str, str]:
    owner: dict[str, str] = {}
    for phase, body in _manifest().get("phases", {}).items():
        for module in body.get("modules", ()):
            owner[module] = phase
    return owner


def _turn_modules() -> dict[str, pathlib.Path]:
    return {
        path.stem: path
        for path in TURN_DIR.glob("*.py")
        if path.name != "__init__.py"
    }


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
