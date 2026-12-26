"""runtime 域归属与依赖方向守护。

`runtime/` 是执行侧的落点，也是最容易重新长成"大泥球"的地方。`architecture/runtime_domains.toml`
给每个模块一个域，本测试把三件事钉住：

1. **完整性**：`runtime/` 下每个模块恰好归属一个域（清单是权威，新增文件不登记就失败）；
2. **子包即域**：域在清单里以子包形式存在时，模块必须真的躺在那个子包里
   （各子域模块不能散落到 `execution/`）；
3. **依赖方向**：域之间的 import 只允许 `[edges]` 声明的方向；新增反向边直接失败。
"""

from __future__ import annotations

import ast
import pathlib
import tomllib

PROJECT_ROOT = pathlib.Path(__file__).parent.parent
RUNTIME = PROJECT_ROOT / "src" / "krelcode" / "scheduling" / "runtime"
MANIFEST = PROJECT_ROOT / "architecture" / "runtime_domains.toml"


def _manifest() -> dict:
    return tomllib.loads(MANIFEST.read_text(encoding="utf-8"))


def _modules() -> dict[str, pathlib.Path]:
    """relative module path (without .py) → file."""
    modules: dict[str, pathlib.Path] = {}
    for path in RUNTIME.rglob("*.py"):
        if path.name == "__init__.py":
            continue
        modules[str(path.relative_to(RUNTIME).with_suffix(""))] = path
    return modules


def _domain_modules() -> dict[str, str]:
    declared: dict[str, str] = {}
    for domain, entries in _manifest()["domains"].items():
        for entry in entries:
            declared[str(entry)] = domain
    return declared


def domain_of(module: str) -> str | None:
    declared = _domain_modules()
    for entry, domain in declared.items():
        if module == entry or module.startswith(entry + "/"):
            return domain
    return None


def test_every_runtime_module_belongs_to_exactly_one_domain() -> None:
    modules = set(_modules())
    unassigned = sorted(name for name in modules if domain_of(name) is None)
    assert not unassigned, (
        "这些 runtime 模块没有域归属（请在 architecture/runtime_domains.toml 登记）："
        f"{unassigned}")


def test_subpackage_domains_live_in_their_own_subpackage() -> None:
    """以目录承载的域（如 orchestration）里，模块必须真的躺在那个目录下。

    单文件域（capacity、state_consistency）不受此约束。
    """
    mismatched: list[str] = []
    for name in _modules():
        domain = domain_of(name)
        if domain is None:
            continue
        if not (RUNTIME / domain).is_dir():
            continue                      # 单文件域：无目录约束
        if not name.startswith(domain + "/"):
            mismatched.append(f"{name} → {domain}")
    assert not mismatched, (
        "这些模块应放进对应域的子包（例如 orchestration/ 下）："
        f"{mismatched}")


def _imports(path: pathlib.Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level:
                # 相对导入：以 krelcode.scheduling.runtime 为基准展开
                depth = node.level - 1
                suffix = node.module or ""
                parts = list(path.relative_to(RUNTIME).parent.parts)
                base = parts[: len(parts) - depth] if depth else parts
                target = ".".join([*base, suffix]) if suffix else ".".join(base)
            else:
                target = node.module or ""
            found.add(target)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
    return found


def test_domain_dependencies_follow_the_declared_directions() -> None:
    allowed = _manifest().get("edges", {})
    violations: list[str] = []
    for name, path in _modules().items():
        source_domain = domain_of(name)
        if source_domain is None:
            continue
        for target in _imports(path):
            marker = "krelcode.scheduling.runtime."
            if marker in target:
                relative = target.split(marker, 1)[1]
            elif not target.startswith("krelcode."):
                relative = target
            else:
                continue
            target_domain = domain_of(relative)
            if target_domain is None or target_domain == source_domain:
                continue
            edge = f"{source_domain} -> {target_domain}"
            if edge not in allowed:
                violations.append(f"{name}: {edge}")
    assert not violations, (
        "runtime 域之间出现了未声明的依赖方向（先判断是否放错了域）："
        f"{sorted(set(violations))}")


def test_manifest_domains_are_not_empty() -> None:
    for domain, entries in _manifest()["domains"].items():
        assert entries, f"空域: {domain}"


# -- 编排单元的恢复语义必须显式 ----------------------------------------------------------------
#
# 子代理不注册 RuntimeTask（没有排队槽、租约、检查点、事件游标），因此**不参与任务恢复**；
# workflow 走 runtime.submit，是持久的。这个差异以前只存在于实现细节里，读者会默认
# "都是编排单元，应该都能 resume"。

def test_subagent_durability_is_declared() -> None:
    from krelcode.scheduling.subagent.models import SUBAGENT_DURABILITY, AgentHandle

    assert SUBAGENT_DURABILITY == "best_effort"
    assert AgentHandle.__dataclass_fields__["resumable"].default is False


def test_spawned_event_carries_resumability() -> None:
    from krelcode.core.events import SubagentSpawned

    event = SubagentSpawned(agent_id="a1", task="do it")

    assert event.resumable is False


def test_agents_command_states_the_recovery_semantics() -> None:
    """`/agents` 输出必须说明子代理不参与恢复，避免用户以为能 resume。"""
    import asyncio
    from types import SimpleNamespace

    from krelcode.state.session.commands.handlers.command_ops import handle_agents

    manager = SimpleNamespace(
        status_lines=lambda: ["sub-1 running · task"],
        definition_lines=lambda: [],
    )
    ctx = SimpleNamespace(
        subagents=manager,
        request=SimpleNamespace(arguments=""),
    )
    result = asyncio.run(handle_agents(ctx))
    rendered = "\n".join(getattr(result, "lines", ()) or ()) or str(result)

    assert "不参与任务恢复" in rendered


def test_agents_command_shows_orchestration_snapshot() -> None:
    """`/agents` 必须让用户看到编排上限/占用，而不只是每代理一行状态。"""
    import asyncio
    from types import SimpleNamespace

    from krelcode.state.session.commands.handlers.command_ops import handle_agents

    manager = SimpleNamespace(
        status_lines=lambda: ["sub-1 running · task"],
        definition_lines=lambda: [],
        orchestration_lines=lambda: [
            "编排: 活动 2/4 · 任务 1 · 子代理 1（derived，max_concurrency+2=4）"],
    )
    ctx = SimpleNamespace(
        subagents=manager,
        request=SimpleNamespace(arguments="list"),
    )
    result = asyncio.run(handle_agents(ctx))
    rendered = "\n".join(getattr(result, "lines", ()) or ()) or str(result)
    assert "编排: 活动 2/4" in rendered
    assert "sub-1 running" in rendered


def test_webui_live_status_includes_orchestration_snapshot() -> None:
    from types import SimpleNamespace

    from krelcode.scheduling.bootstrap.composition.webui_live import _orchestration_status

    class _Snapshot:
        def as_dict(self) -> dict[str, object]:
            return {"total": 4, "active_tasks": 1, "active_subagents": 1}

    core = SimpleNamespace(
        subagents=SimpleNamespace(
            orchestration_limiter=SimpleNamespace(snapshot=lambda: _Snapshot())))
    status = _orchestration_status(core)
    assert status is not None
    assert status["total"] == 4
    assert _orchestration_status(SimpleNamespace(subagents=None)) is None

    class _Broken:
        def snapshot(self) -> object:
            raise RuntimeError("limiter gone")

    broken = SimpleNamespace(
        subagents=SimpleNamespace(orchestration_limiter=_Broken()))
    broken_status = _orchestration_status(broken)
    assert broken_status is not None
    assert "limiter gone" in str(broken_status.get("observation_error"))
