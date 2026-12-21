"""scripts/ 下脚本的静态守护（防语法腐化；真模型验收本身需 API key，不在离线套件内）。"""

import ast
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_real_acceptance_script_parses_and_structured():
    script = ROOT / "scripts" / "real_acceptance.py"
    assert script.is_file()
    tree = ast.parse(script.read_text(encoding="utf-8"))
    names = {n.name for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    # 7 个阶段函数 + 装配 + 主流程
    for expected in ("stage_chat", "stage_tool_call", "stage_file_ops",
                     "stage_run_command", "stage_context_injection",
                     "stage_session_record", "stage_usage",
                     "build_stack", "run_acceptance", "main"):
        assert expected in names, f"缺少 {expected}"


def test_real_acceptance_starts_against_current_modules() -> None:
    """`--help` 必须能导入当前的规范模块路径（防 compat 门面退休后脚本静默失效）。"""
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "real_acceptance.py"), "--help"],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "Krelcode 真模型验收" in result.stdout


def _entry_scripts() -> list[Path]:
    return sorted(
        path for path in (ROOT / "scripts").iterdir()
        if path.suffix in (".py", ".sh") and not path.name.startswith("_")
    )


def test_scripts_have_shebang_and_executable_bit() -> None:
    problems: list[str] = []
    for path in _entry_scripts():
        text = path.read_text(encoding="utf-8")
        expected_shebang = "#!/usr/bin/env python3" if path.suffix == ".py" else "#!/usr/bin/env bash"
        if not text.startswith(expected_shebang):
            problems.append(f"{path.name}: missing {expected_shebang}")
        if not os.access(path, os.X_OK):
            problems.append(f"{path.name}: missing executable bit")
    assert not problems, problems


def test_sys_path_bootstrap_is_centralized() -> None:
    """脚本只能通过 scripts/_bootstrap.py 改 sys.path，禁止各写一份。"""
    offenders: list[str] = []
    for path in sorted((ROOT / "scripts").glob("*.py")):
        if path.name == "_bootstrap.py":
            continue
        if "sys.path" in path.read_text(encoding="utf-8"):
            offenders.append(path.name)
        if path.suffix == ".py" and path.name in (
                "check_compatibility_facades.py", "real_acceptance.py"):
            assert "ensure_repo_paths" in path.read_text(encoding="utf-8"), (
                f"{path.name} 导入了仓库代码却没有使用 _bootstrap.ensure_repo_paths()")
    assert not offenders, offenders


def test_scripts_readme_lists_every_entry_script() -> None:
    readme = (ROOT / "scripts" / "README.md").read_text(encoding="utf-8")
    missing = [
        path.name for path in _entry_scripts() if path.name not in readme
    ]
    assert not missing, f"scripts/README.md 未登记: {missing}"
