"""contracts 域归属守护。

`contracts/` 是所有跨层语义的归宿，168 个模块、约 59k 行——最容易变成"第二内核"。
`architecture/contracts_domains.toml` 给每个模块一个域，本测试把这份清单钉在代码上：

1. **完整性**：`contracts/` 下每个模块必须恰好登记一次（聚合面单列）。新增文件不
   登记就失败——"无主契约"不会再悄悄长出来。
2. **前缀一致**：域内模块必须共享前缀（`team_*` 属于 `team`），这样按名字就能猜到
   归属；例外必须写进 `[prefix_exceptions]`。
3. **聚合面只做再导出**：`__init__` / `_aggregateN` 不允许定义类或函数。

拆分超限文件时的目标域是确定的：拆出来的文件留在原域，并在清单里补登记。
"""

from __future__ import annotations

import ast
import pathlib
import tomllib

PROJECT_ROOT = pathlib.Path(__file__).parent.parent
CONTRACTS_DIR = PROJECT_ROOT / "src" / "krelcode" / "contracts"
MANIFEST = PROJECT_ROOT / "architecture" / "contracts_domains.toml"


def _manifest() -> dict:
    return tomllib.loads(MANIFEST.read_text(encoding="utf-8"))


def _actual_modules() -> set[str]:
    return {path.stem for path in CONTRACTS_DIR.glob("*.py")}


def _declared() -> dict[str, str]:
    """module → domain (aggregation modules map to ``"aggregation"``)."""
    manifest = _manifest()
    declared: dict[str, str] = {}
    for name in manifest["aggregation"]["modules"]:
        declared[name] = "aggregation"
    for domain, modules in manifest["domains"].items():
        for name in modules:
            declared[name] = domain
    return declared


def test_every_contracts_module_has_exactly_one_domain() -> None:
    actual = _actual_modules()
    declared = _declared()

    duplicates = [
        name for name, count in
        {n: list(declared).count(n) for n in declared}.items()
        if count > 1
    ]
    assert not duplicates, f"重复登记: {duplicates}"
    assert not (actual - set(declared)), (
        f"新增的 contracts 模块未登记域: {sorted(actual - set(declared))}")
    assert not (set(declared) - actual), (
        f"清单里有过期条目: {sorted(set(declared) - actual)}")


def test_domains_are_not_empty_and_are_named() -> None:
    for domain, modules in _manifest()["domains"].items():
        assert modules, f"空域: {domain}"
        assert domain.islower(), f"域名应小写: {domain}"


def test_prefix_exceptions_are_exactly_the_current_ones() -> None:
    """例外清单只降不升：新增模块必须符合前缀规则，改名后要删掉旧条目。"""
    exceptions = set(_manifest().get("prefix_exceptions", {}).get("modules", ()))
    declared = _declared()
    assert not (exceptions - set(declared)), (
        f"prefix_exceptions 里有不存在或未归属的模块: {sorted(exceptions - set(declared))}")
    actual = {
        name for domain, modules in _manifest()["domains"].items()
        for name in modules
        if not (name == domain or name.startswith(domain + "_"))
    }
    assert exceptions == actual, {
        "新增例外需要显式登记（并说明为何不按域前缀命名）": sorted(actual - exceptions),
        "已不再违反前缀规则，请从清单删除": sorted(exceptions - actual),
    }


def test_domain_members_share_a_prefix() -> None:
    exceptions = set(_manifest().get("prefix_exceptions", {}).get("modules", ()))
    violations: list[str] = []
    for domain, modules in _manifest()["domains"].items():
        for name in modules:
            if name in exceptions:
                continue
            if not (name == domain or name.startswith(domain + "_")):
                violations.append(f"{name} → {domain}")
    assert not violations, (
        "域内模块应共享前缀；跨域复用的通用模块请考虑拆分，"
        f"确属例外则登记到 [prefix_exceptions]：{violations}")


def test_aggregation_modules_only_reexport() -> None:
    offenders: list[str] = []
    for name in _manifest()["aggregation"]["modules"]:
        path = CONTRACTS_DIR / f"{name}.py"
        if not path.is_file():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                offenders.append(f"{name}.py:{node.name}")
    assert not offenders, f"聚合面不允许定义代码: {offenders}"
