"""工作区文件遍历与检索预筛的操作契约。

这些测试锁住三件事：

1. 共享遍历 `iter_workspace_files` 的安全语义与旧实现一致（symlink 逃逸、
   硬链接、隐藏/依赖目录、敏感路径、后缀/包含/大小过滤）；
2. `classify_secret_relative` 与 `classify_secret_path` 判定等价——遍历热路径
   允许省掉 realpath，但不允许改变结论；
3. 检索预筛（`filter_files_containing`）只会缩小集合，从不漏掉候选；以及
   `repo_map` 的快照能在新进程里省掉重复解析。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from krelcode.contracts.tool import TurnAbortSignal
from krelcode.core.secret_guard import (
    classify_secret_path,
    classify_secret_relative,
)
from krelcode.execution.tools.repo_index import RepoMapIndex
from krelcode.execution.tools.workspace_files import iter_workspace_files, resolve_in_workspace_file
from krelcode.execution.tools.workspace_search import RipgrepExecutionError, filter_files_containing


class _Abort(TurnAbortSignal):
    def check(self) -> None:
        return None


def _relatives(root: Path, **kwargs) -> list[str]:
    return [
        entry.relative
        for entry in iter_workspace_files(
            base=root, workspace_root=root, abort=_Abort(), **kwargs)
    ]


# -- 共享遍历的安全语义 ------------------------------------------------------------

def test_iteration_prunes_hidden_dependency_and_secret_files(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src/app.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "src/.hidden.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/dep.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / ".env").write_text("TOKEN=1\n", encoding="utf-8")
    (tmp_path / "credentials.json").write_text("{}\n", encoding="utf-8")

    assert _relatives(tmp_path) == ["src/app.py"]


def test_iteration_rejects_symlink_escape_and_hardlinks(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    root = tmp_path / "ws"
    root.mkdir()
    (root / "inside.txt").write_text("ok\n", encoding="utf-8")
    os.symlink(outside, root / "link.txt")
    os.link(outside, root / "hardlink.txt")

    assert _relatives(root) == ["inside.txt"]


def test_iteration_honours_suffix_include_and_size_filters(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("x\n", encoding="utf-8")
    (tmp_path / "big.py").write_text("y = 1\n" * 500, encoding="utf-8")

    assert _relatives(tmp_path, suffixes=frozenset({".py"})) == [
        "a.py", "big.py"]
    assert _relatives(tmp_path, include="*.txt") == ["b.txt"]
    assert _relatives(tmp_path, suffixes=frozenset({".py"}), max_bytes=100) == [
        "a.py"]


def test_iteration_is_sorted_and_deterministic(tmp_path: Path) -> None:
    for name in ("c.py", "a.py", "b.py"):
        (tmp_path / name).write_text("x = 1\n", encoding="utf-8")
    first = _relatives(tmp_path)
    second = _relatives(tmp_path)
    assert first == ["a.py", "b.py", "c.py"] == second


def test_resolve_in_workspace_file_rejects_outside_paths(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("x\n", encoding="utf-8")

    assert resolve_in_workspace_file(root / "missing.txt", root) is None
    assert resolve_in_workspace_file(outside, root) is None
    inside = root / "inside.txt"
    inside.write_text("x\n", encoding="utf-8")
    entry = resolve_in_workspace_file(inside, root)
    assert entry is not None and entry.relative == "inside.txt"


# -- 相对路径判定与路径判定等价 ----------------------------------------------------

@pytest.mark.parametrize("relative", [
    ".env", ".env.local", "krelcode.toml", "a/b/.git/config",
    ".config/gh/hosts.yml", ".config/gcloud/app", ".config/other/app",
    "credentials.json", "creds/credentials-prod.json", "tls/x.pem",
    "id_rsa", "id_ed25519_sk", "secrets.yaml", ".npmrc", ".vault-token",
    "src/app.py", "tests/test_app.py", "docs/readme.md",
    "deep/nested/level/file.keystore",
])
def test_relative_classification_matches_path_classification(
    tmp_path: Path, relative: str
) -> None:
    target = tmp_path / relative
    assert classify_secret_relative(relative) == classify_secret_path(
        target, tmp_path)


def test_relative_classification_needs_no_filesystem(tmp_path: Path) -> None:
    # 不存在的路径也必须给出一致结论（遍历期只用字符串判定）。
    missing = tmp_path / "ghost" / ".env"
    assert not missing.exists()
    assert classify_secret_relative("ghost/.env") == classify_secret_path(
        missing, tmp_path)


# -- 检索预筛 -------------------------------------------------------------------

def test_prefilter_keeps_only_matching_files(tmp_path: Path) -> None:
    hit = tmp_path / "hit.py"
    hit.write_text("value = Symbol\n", encoding="utf-8")
    miss = tmp_path / "miss.py"
    miss.write_text("value = other\n", encoding="utf-8")

    result = filter_files_containing_sync(
        files=(hit, miss), needle="Symbol", backend="python")
    assert result == (hit,)


def test_prefilter_falls_back_to_full_list_without_ripgrep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = tmp_path / "a.py"
    first.write_text("x = 1\n", encoding="utf-8")
    second = tmp_path / "b.py"
    second.write_text("y = 2\n", encoding="utf-8")

    monkeypatch.setattr(
        "krelcode.execution.tools.workspace_search.shutil.which", lambda _name: None)
    result = filter_files_containing_sync(files=(first, second), needle="nope")
    # 无 ripgrep 时退回 Python 精确判定（这里仍是子集），不会因为缺少工具丢候选。
    assert result == ()


def test_prefilter_rg_failure_returns_all_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "a.py"
    path.write_text("x = 1\n", encoding="utf-8")

    async def boom(**_kwargs):
        raise RipgrepExecutionError("backend broke")

    monkeypatch.setattr(
        "krelcode.execution.tools.workspace_search._ripgrep_files_containing", boom)
    monkeypatch.setattr(
        "krelcode.execution.tools.workspace_search.shutil.which", lambda _name: "/bin/rg")
    assert filter_files_containing_sync(files=(path,), needle="x") == (path,)


def filter_files_containing_sync(*, files, needle, backend="auto"):
    import asyncio

    return asyncio.run(filter_files_containing(
        files=files, needle=needle, abort=_Abort(), backend=backend))


# -- repo_map 快照 --------------------------------------------------------------

def _write_project(root: Path) -> None:
    (root / "pkg").mkdir(parents=True)
    (root / "pkg/service.py").write_text(
        "class Service:\n"
        "    def run(self, item):\n"
        "        return item\n"
        "\n"
        "def helper(value):\n"
        "    return value\n",
        encoding="utf-8",
    )


def test_repo_map_snapshot_is_reused_by_a_fresh_index(tmp_path: Path) -> None:
    _write_project(tmp_path)
    first = RepoMapIndex().build(tmp_path, tmp_path)
    assert first.parsed_files == 1

    fresh = RepoMapIndex().build(tmp_path, tmp_path)
    assert fresh.parsed_files == 0
    assert fresh.reused_files == 1
    assert [f.symbols for f in fresh.files] == [f.symbols for f in first.files]


def test_repo_map_snapshot_is_invalidated_by_content_change(
    tmp_path: Path,
) -> None:
    _write_project(tmp_path)
    RepoMapIndex().build(tmp_path, tmp_path)
    target = tmp_path / "pkg/service.py"
    target.write_text(
        "class Service:\n    def renamed(self):\n        return 1\n",
        encoding="utf-8",
    )

    rebuilt = RepoMapIndex().build(tmp_path, tmp_path)
    assert rebuilt.parsed_files == 1
    symbols = [symbol[2] for symbol in rebuilt.files[0].symbols]
    assert "def renamed(self)" in symbols


def test_repo_map_snapshot_survives_corruption(tmp_path: Path) -> None:
    _write_project(tmp_path)
    RepoMapIndex().build(tmp_path, tmp_path)
    snapshot = tmp_path / ".krelcode" / "semantics" / "repo-map-index.json"
    assert snapshot.is_file()
    snapshot.write_text("{not json", encoding="utf-8")

    rebuilt = RepoMapIndex().build(tmp_path, tmp_path)
    assert rebuilt.parsed_files == 1
