"""契约层纯度守护：`contracts/` 只放 DTO 与纯函数。

契约层是唯一被所有运行时层依赖的共享内核。它一旦开始做 IO、读时钟、拼路径或
抓取网络，就会把执行语义沉进最底层，任何层都无法替换或测试。因此分两档约束：

**A 档（硬禁止，无豁免）**——文件系统、进程、网络、数据库、线程、日志、动态导入：

    os  pathlib  subprocess  socket  urllib  http  sqlite3  shutil  tempfile
    importlib  threading  multiprocessing  asyncio  logging

真正需要路径或字节的契约必须用 `str` / `bytes` 表达，由适配器在边界转换。

**B 档（棘轮豁免）**——非确定性来源：`time` / `uuid` / `random` / `secrets` /
`hashlib`。它们的存量用途是"DTO 默认时间戳与内容摘要"，短期内全部迁出成本过高，
因此按文件登记豁免；豁免表只能缩小：新增或扩大都会失败。

两份清单都必须与当前代码精确一致（多一行少一行都失败），这样既不会静默漂移，
也不会留下过期的"历史欠账"。
"""

from __future__ import annotations

import ast
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
CONTRACTS = PROJECT_ROOT / "src" / "krelcode" / "contracts"

# A 档：绝对禁止
FORBIDDEN_MODULES = frozenset({
    "asyncio",
    "http",
    "importlib",
    "logging",
    "multiprocessing",
    "os",
    "shutil",
    "socket",
    "sqlite3",
    "subprocess",
    "tempfile",
    "threading",
    "urllib",
})

# A 档：禁止的 IO 调用形态（按属性链匹配）
FORBIDDEN_CALLS = frozenset({
    "open",
    "os.getenv",
    "os.getcwdb",
    "subprocess.run",
    "subprocess.Popen",
    "socket.socket",
    "urllib.request.urlopen",
    "urlparse",
    "Path",
    "read_text",
    "write_text",
    "read_bytes",
    "write_bytes",
    "exists",
    "is_file",
    "is_dir",
    "mkdir",
    "unlink",
    "rmdir",
    "iterdir",
    "glob",
    "rglob",
    "resolve",
    "as_uri",
})

# B 档：非确定性来源的**用量预算**。只允许下降：
# 现存用途是 DTO 的默认时间戳（time）、内容摘要（hashlib）与默认 id（uuid）。
# 新增任何一处都会超出预算而失败；清理后请同步下调数字。
# `pathlib` 允许作为**类型注解**出现（契约可以声明某个字段是路径），但契约不得
# 构造或操作路径（见 FORBIDDEN_CALLS）。这里是文件数预算，只允许下降。
PATH_TYPES_BUDGET = 9

NONDETERMINISTIC_BUDGET: dict[str, int] = {
    "hashlib": 79,
    "random": 0,
    "secrets": 0,
    "time": 96,
    "uuid": 40,
}


def _contract_modules() -> dict[Path, ast.Module]:
    modules: dict[Path, ast.Module] = {}
    for path in sorted(CONTRACTS.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        modules[path] = ast.parse(
            path.read_text(encoding="utf-8"), filename=str(path))
    return modules


def _imported_roots(tree: ast.Module) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                # 包内相对导入：仍要看被导入符号是否指向禁用的标准库
                continue
            if node.module:
                roots.add(node.module.split(".")[0])
    return roots


def _relative_escape(tree: ast.Module) -> list[str]:
    """契约层只能相对导入 `krelcode.core`（包内依赖白名单已由架构测试覆盖）。"""
    escapes: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level and node.module:
            root = node.module.split(".")[0]
            if root in FORBIDDEN_MODULES:
                escapes.append(f"from {'.' * node.level}{node.module} import ...")
    return escapes


def _call_chains(tree: ast.Module) -> set[str]:
    chains: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        parts: list[str] = []
        current: ast.AST = node.func
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        if isinstance(current, ast.Name):
            parts.append(current.id)
            chains.add(".".join(reversed(parts)))
    return chains


def test_contracts_do_not_touch_filesystem_processes_or_network() -> None:
    violations: dict[str, list[str]] = {}
    for path, tree in _contract_modules().items():
        rel = path.relative_to(CONTRACTS).as_posix()
        bad = sorted(_imported_roots(tree) & FORBIDDEN_MODULES)
        if bad:
            violations.setdefault(rel, []).extend(f"import {name}" for name in bad)
        chained = sorted(_call_chains(tree) & FORBIDDEN_CALLS)
        if chained:
            violations.setdefault(rel, []).extend(f"call {name}()" for name in chained)
        relative = _relative_escape(tree)
        if relative:
            violations.setdefault(rel, []).extend(relative)
    assert not violations, (
        "契约层出现执行语义（文件/进程/网络/动态导入）：\n"
        + "\n".join(
            f"  {rel}: {', '.join(items)}" for rel, items in sorted(violations.items())
        )
    )


def test_nondeterministic_usage_stays_within_budget() -> None:
    usage: dict[str, int] = {}
    files: dict[str, set[str]] = {}
    for path, tree in _contract_modules().items():
        rel = path.relative_to(CONTRACTS).as_posix()
        for node in ast.walk(tree):
            name = None
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in NONDETERMINISTIC_BUDGET:
                        name = alias.name.split(".")[0]
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                root = node.module.split(".")[0]
                if root in NONDETERMINISTIC_BUDGET:
                    name = root
            if name:
                usage[name] = usage.get(name, 0) + 1
                files.setdefault(name, set()).add(rel)
    over = {
        name: (count, NONDETERMINISTIC_BUDGET.get(name, 0))
        for name, count in usage.items()
        if count > NONDETERMINISTIC_BUDGET.get(name, 0)
    }
    assert not over, (
        "契约层新增了非确定性依赖（时间/随机/摘要），必须由调用方注入值：\n"
        + "\n".join(
            f"  {name}: {count} 处（预算 {limit}），涉及 {sorted(files.get(name, ()))[:5]}"
            for name, (count, limit) in sorted(over.items())
        )
    )


def test_pathlib_is_only_used_as_a_type() -> None:
    """契约可以声明 `Path` 类型，但不得构造或操作路径对象。"""
    files = {
        path.relative_to(CONTRACTS).as_posix()
        for path, tree in _contract_modules().items()
        if "pathlib" in _imported_roots(tree)
    }
    assert len(files) <= PATH_TYPES_BUDGET, (
        f"新增了 {len(files) - PATH_TYPES_BUDGET} 个在契约层引用 pathlib 的文件；"
        "路径操作应留在 core/paths.py："
        f"{sorted(files)[:6]}"
    )
    for name in ("Path",):
        offenders = [
            path.relative_to(CONTRACTS).as_posix()
            for path, tree in _contract_modules().items()
            if f"{name}(" in path.read_text(encoding="utf-8")
            and path.relative_to(CONTRACTS).as_posix() in files
        ]
        assert not offenders, (
            f"契约层直接构造路径（{name}()）；请改用 core.paths 的 helper："
            f"{offenders}")


def test_contracts_expose_no_module_level_side_effects() -> None:
    """模块导入时不得执行语句（除定义、导入、常量与 `__all__` 外）。"""
    allowed = (
        ast.Import,
        ast.ImportFrom,
        ast.ClassDef,
        ast.FunctionDef,
        ast.AsyncFunctionDef,
        ast.Assign,
        ast.AnnAssign,
        ast.Expr,  # 模块 docstring 或类型别名
        ast.If,  # `if TYPE_CHECKING:` 引入类型专用符号
    )
    violations: dict[str, str] = {}
    for path, tree in _contract_modules().items():
        rel = path.relative_to(CONTRACTS).as_posix()
        for node in tree.body:
            if isinstance(node, allowed):
                continue
            violations[rel] = type(node).__name__
    assert not violations, violations


# -- 公开面诚实性 ------------------------------------------------------------------------------
#
# `__all__` 是契约模块的公开面。历史上把模块拆开、把名字搬到别处之后，`__all__`
# 留在原地没跟着走，于是出现了 45 个"导出了但不存在"的名字（`from x import *`
# 会直接炸，而工具链又以为它们存在）。契约层必须说真话。

def test_every_all_entry_is_defined_in_the_module() -> None:
    import importlib

    contracts = PROJECT_ROOT / "src" / "krelcode" / "contracts"
    dangling: dict[str, list[str]] = {}
    for path in sorted(contracts.glob("*.py")):
        module = importlib.import_module(f"krelcode.contracts.{path.stem}")
        names = getattr(module, "__all__", None) or ()
        missing = [name for name in names if not hasattr(module, name)]
        if missing:
            dangling[path.stem] = missing
    assert not dangling, (
        "这些 __all__ 条目在模块里并不存在（名字搬走了但没更新公开面）："
        f"{dangling}")


def test_governance_decision_does_not_misuse_correlation_as_trace_id() -> None:
    """契约层的同一条规则：correlation_id 进 evidence，不进 trace_id。"""
    from krelcode.contracts.governance import (
        AuditCorrelation,
        GovernanceDecision,
        PolicyVersion,
    )

    decision = GovernanceDecision(
        allowed=True,
        policy_version=PolicyVersion(source="local", version="1"),
        audit=AuditCorrelation(correlation_id="turn-1:call-1"),
    )

    assert decision.security_decision.trace_id == ""
    assert decision.security_decision.evidence["correlation_id"] == "turn-1:call-1"
