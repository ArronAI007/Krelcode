from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent


def test_runtime_stays_dependency_free_and_dev_extra_is_explicit():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    project = pyproject["project"]

    assert project["dependencies"] == []
    dev_requirements = project["optional-dependencies"]["dev"]
    # Version pins are allowed; the point is that the dev extra stays explicit.
    assert {
        re.split(r"[<>=!~]", requirement, maxsplit=1)[0]
        for requirement in dev_requirements
    } == {"pytest", "pytest-timeout", "mypy", "ruff"}
    mypy = pyproject["tool"]["mypy"]
    assert mypy["strict"] is True
    assert mypy["files"] == ["src/krelcode"]
    ruff = pyproject["tool"]["ruff"]
    assert ruff["line-length"] == 100
    assert ruff["target-version"] == "py311"
    # 只启用语法/未定义名称这类致命规则；存量 unused-import 清理后再扩大。
    assert pyproject["tool"]["ruff"]["lint"]["select"] == [
        "E9", "F63", "F7", "F82"]


def test_pytest_config_provides_src_and_default_timeout():
    pytest_config = tomllib.loads(
        (ROOT / "pyproject.toml").read_text()
    )["tool"]["pytest"]["ini_options"]
    # conftest.py 不再手写 sys.path；源码路径由 pytest 配置提供。
    assert pytest_config["pythonpath"] == ["src"]
    assert not (ROOT / "conftest.py").exists()
    assert int(pytest_config["timeout"]) == 180


CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


@pytest.mark.skipif(
    not CI_WORKFLOW.exists(),
    reason=".github/ 不入库：干净 clone 里没有 workflow 文件，跳过 CI 契约检查",
)
def test_primary_ci_covers_required_platforms_and_guarantees():
    workflow = CI_WORKFLOW.read_text()

    for value in (
        "ubuntu-latest",
        "macos-latest",
        '"3.11"',
        '"3.12"',
        "tests/test_architecture.py",
        "python -m mypy",
        "python -m pytest -q",
        "python -m build",
    ):
        assert value in workflow
    assert "install-smoke:" in workflow
    assert "typescript-sdk:" in workflow
    assert "vscode-extension:" in workflow
