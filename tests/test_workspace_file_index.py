"""Safe-file index reuse for repeated grep calls."""

from __future__ import annotations


def test_workspace_file_index_reuses_until_tree_changes(tmp_path, monkeypatch):
    from krelcode.contracts.tool import TurnAbortSignal
    from krelcode.execution.tools import workspace_search

    (tmp_path / "a.py").write_text("x\n", encoding="utf-8")
    calls = []
    real = workspace_search._iter_safe_search_files

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(workspace_search, "_iter_safe_search_files", counting)
    index = workspace_search.WorkspaceFileIndex()
    abort = TurnAbortSignal()

    first = index.files(tmp_path, tmp_path, "*.py", abort)
    second = index.files(tmp_path, tmp_path, "*.py", abort)
    assert [path.name for path in first] == ["a.py"]
    assert first == second
    assert len(calls) == 1

    (tmp_path / "b.py").write_text("y\n", encoding="utf-8")
    third = index.files(tmp_path, tmp_path, "*.py", abort)
    assert [path.name for path in third] == ["a.py", "b.py"]
    assert len(calls) == 2
