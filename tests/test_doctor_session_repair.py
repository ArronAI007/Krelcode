"""doctor 的会话协议校验与就地修复（T028）。

对应 `contracts/history-repair.md` C-4.1/C-4.2：先报告"能不能直接 resume"，
再给一条 dry-run 优先、写回前备份的修复命令。
"""

from __future__ import annotations

import json
from pathlib import Path

from krelcode.core.messages import unpaired_tool_calls
from krelcode.doctor import (
    STATUS_FAIL,
    STATUS_OK,
    check_session_history,
    repair_session_file,
)
from krelcode.state.session.session_files import load_history_report


def _write_broken(path: Path, *, truncated_tail: bool = False) -> None:
    records = [
        {"type": "session_start", "ts": 1, "session_id": "s", "title": ""},
        {"type": "history", "ts": 2, "messages": [
            {"role": "user", "content": "读一下配置"},
            {"role": "assistant", "content": "我来读"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call-1", "name": "read_file",
                 "arguments": {"path": "README.md"}},
            ]},
        ]},
    ]
    body = "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n"
    if truncated_tail:
        body += '{"type": "history", "messages": [{"role": "user", "con\n'
    path.write_text(body, encoding="utf-8")


def test_check_reports_unpaired_tool_call_as_failure(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    _write_broken(path)

    result = check_session_history(path)

    assert result.status == STATUS_FAIL
    assert "缺少配对结果" in result.detail
    assert "--repair-session" in result.detail, "必须给出可执行修复命令"


def test_check_reports_missing_file(tmp_path: Path) -> None:
    result = check_session_history(tmp_path / "nope.jsonl")
    assert result.status == STATUS_FAIL
    assert "文件不存在" in result.detail


def test_dry_run_does_not_touch_the_file(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    _write_broken(path)
    before = path.read_text(encoding="utf-8")

    lines = repair_session_file(path, apply=False)

    assert path.read_text(encoding="utf-8") == before
    assert any("dry-run" in line for line in lines)
    assert any("--apply" in line for line in lines)


def test_apply_backs_up_and_repairs(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    _write_broken(path, truncated_tail=True)

    lines = repair_session_file(path, apply=True)

    backups = list(tmp_path.glob("session.jsonl.bak-*"))
    assert backups, "写回前必须留备份"
    assert any("已修复" in line for line in lines)
    assert any("残行" in line for line in lines)

    messages, report = load_history_report(path, repair=False)
    assert unpaired_tool_calls(messages) == 0, "修复后协议必须合法"
    assert report.dropped_records == 0, "快照之后的残行应被清掉"
    assert check_session_history(path).status == STATUS_OK


def test_repair_is_noop_for_healthy_session(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    records = [{"type": "history", "ts": 1, "messages": [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ]}]
    path.write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    assert check_session_history(path).status == STATUS_OK
    lines = repair_session_file(path, apply=True)
    assert any("无需修复" in line for line in lines)
    assert not list(tmp_path.glob("*.bak-*")), "无需修复时不应产生备份"


def test_native_json_session_is_not_rewritten(tmp_path: Path) -> None:
    path = tmp_path / "session.json"
    path.write_text("{}", encoding="utf-8")
    lines = repair_session_file(path, apply=True)
    assert any("不支持就地修复" in line for line in lines)
