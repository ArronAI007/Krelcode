from __future__ import annotations

import re
import tomllib
from pathlib import Path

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
    } == {"pytest", "pytest-timeout", "mypy"}
    mypy = pyproject["tool"]["mypy"]
    assert mypy["strict"] is True
    assert mypy["files"] == ["src/krelcode"]


def test_primary_ci_covers_required_platforms_and_guarantees():
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()

    for value in (
        "ubuntu-latest",
        "macos-latest",
        "windows-latest",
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
