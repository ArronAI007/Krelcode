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
import re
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
        for name in prefix_violations(domain, modules)
    }
    assert exceptions == actual, {
        "新增例外需要显式登记（并说明为何不按域前缀命名）": sorted(actual - exceptions),
        "已不再违反前缀规则，请从清单删除": sorted(exceptions - actual),
    }


def test_domain_members_share_a_prefix() -> None:
    exceptions = set(_manifest().get("prefix_exceptions", {}).get("modules", ()))
    violations: list[str] = []
    for domain, modules in _manifest()["domains"].items():
        for name in sorted(prefix_violations(domain, modules)):
            if name in exceptions:
                continue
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


# -- 派生与形状分离 ---------------------------------------------------------------------------
#
# contracts 里最贵的错误不是文件太长，而是"造形状的函数"住在"形状"里：读者以为在
# 看字段定义，实际在读业务推导；改动时也分不清是改契约还是改策略。
#
# 规则：一个模块如果定义了 3 个以上 dataclass（即它是 DTO 模块），它的顶层公开函数
# 就不许返回这些 DTO。序列化/反序列化（from_/to_/as_）是形状自身的职责，放行。
# 派生逻辑请放在 `*_derivation.py` / `*_state_objects.py` 这类模块里。

_DTO_MIN_COUNT = 3
_SERIALIZATION_PREFIXES = ("from_", "to_", "as_")


def _is_dataclass(node: ast.ClassDef) -> bool:
    """``@dataclass`` may be a bare name or a call (``@dataclass(frozen=True)``)."""
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Name) and target.id == "dataclass":
            return True
        if isinstance(target, ast.Attribute) and target.attr == "dataclass":
            return True
    return False


def prefix_violations(domain: str, members: list[str]) -> set[str]:
    """域内成员命名规则。

    允许三类：`<domain>` 本身、`<domain>_*`、以及 `<x>_derivation`（跟着它的 DTO
    模块 `<x>` 走——派生模块继承被派生对象的命名，不该为它另造一个域名）。
    """
    member_set = set(members)
    offenders: set[str] = set()
    for name in members:
        if name == domain or name.startswith(domain + "_"):
            continue
        if name.endswith("_derivation") and name[: -len("_derivation")] in member_set:
            continue
        offenders.add(name)
    return offenders


def _dto_modules() -> dict[str, set[str]]:
    modules: dict[str, set[str]] = {}
    for path in sorted(CONTRACTS_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        dtos = {node.name for node in tree.body
                if isinstance(node, ast.ClassDef) and _is_dataclass(node)}
        if len(dtos) >= _DTO_MIN_COUNT:
            modules[path.stem] = dtos
    return modules


def derivation_violations() -> set[str]:
    """DTO modules that still build their own shapes (``module.function``)."""
    offenders: set[str] = set()
    for stem, dtos in _dto_modules().items():
        tree = ast.parse((CONTRACTS_DIR / f"{stem}.py").read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef):
                continue
            if node.name.startswith("_") or node.name.startswith(
                    _SERIALIZATION_PREFIXES):
                continue
            returns = ast.unparse(node.returns) if node.returns else ""
            if any(re.search(rf"\b{dto}\b", returns) for dto in dtos):
                offenders.add(f"{stem}.{node.name}")
    return offenders


def test_derivation_functions_do_not_live_in_dto_modules() -> None:
    """派生逻辑不许住在 DTO 模块里。

    历史遗留（20 条）已全部迁往 `*_derivation.py`，`[derivation_exceptions]` 现已
    清空并从清单里删除。若将来确有必要新增例外，必须同时补上该表并在评审中说明
    为什么不能迁移——本测试默认认为"没有例外"。
    """
    exceptions = set(
        _manifest().get("derivation_exceptions", {}).get("functions", ()))
    actual = derivation_violations()

    assert actual <= exceptions or exceptions == actual, (
        "新增的派生函数落在了 DTO 模块里（请移到 *_derivation.py / "
        f"*_state_objects.py）：\n  " + "\n  ".join(sorted(actual - exceptions)))
    stale = sorted(exceptions - actual)
    assert not stale, (
        "以下条目已不再违反规则，请从 [derivation_exceptions] 删除："
        f"{stale}")
