"""CLI for the trace-to-test replay harness."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Mapping, Sequence

from krelcode.core.layout import WorkspaceLayout
from .replay_harness import (
    REPLAY_FIXTURE_SCHEMA,
    REPLAY_REPORT_SCHEMA,
    ReplayFixtureError,
    ReplayHarness,
    build_replay_fixture,
    list_replay_fixtures,
    load_replay_fixture,
    promote_replay_failure,
    run_replay_gate,
    save_replay_fixture,
    save_replay_regression_case,
)


def _load_events_file(path: Path) -> list[dict[str, object]]:
    text = Path(path).read_text(encoding="utf-8")
    if not text.strip():
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        rows: list[dict[str, object]] = []
        for line in text.splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            if isinstance(item, Mapping):
                rows.append(dict(item))
        return rows
    if isinstance(parsed, list):
        return [dict(item) for item in parsed if isinstance(item, Mapping)]
    if isinstance(parsed, Mapping):
        raw = parsed.get("events")
        if isinstance(raw, list):
            return [dict(item) for item in raw if isinstance(item, Mapping)]
        return [dict(parsed)]
    return []


def _text_report(report: Mapping[str, object]) -> str:
    lines = [
        "Krelcode Replay Harness",
        f"fixture: {report.get('fixture_id', '')} · verdict: {report.get('verdict', 'unknown')}",
        f"passed={report.get('passed')} · external_system_called={report.get('external_system_called')} · mocked={report.get('mocked')}",
    ]
    raw_checks = report.get("checks")
    for item in raw_checks if isinstance(raw_checks, list) else []:
        if isinstance(item, Mapping):
            lines.append(f"  [{'OK' if item.get('passed') else 'FAIL'}] {item.get('id')}: {item.get('detail')}")
    semantic = report.get("semantic")
    if isinstance(semantic, Mapping):
        lines.append(f"  [SEMANTIC] provider={semantic.get('provider')} score={semantic.get('score')} "
                     f"authoritative={semantic.get('authoritative')} blocking={semantic.get('blocking')}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="krelcode benchmark replay",
        description="Trace-to-test replay harness (scrubbed fixtures, strict mocks, hard assertions).")
    parser.add_argument("--workspace", default=".", help="工作区根目录（保存 fixture/报告）")
    parser.add_argument("--events", default="", help="从事件 JSON/JSONL 构建 fixture 并回放")
    parser.add_argument("--fixture", default="", help="回放已保存 fixture 文件路径")
    parser.add_argument("--run-all", action="store_true", help="运行已保存的全部 replay fixtures")
    parser.add_argument("--list", action="store_true", help="列出已保存 fixtures")
    parser.add_argument("--fixture-id", default="", help="新 fixture 的 id")
    parser.add_argument("--task", default="", help="新 fixture 的 task 描述")
    parser.add_argument("--save-fixture", action="store_true", help="保存构建的 fixture 到工作区")
    parser.add_argument("--allow-unsafe-replay", action="store_true", help="显式允许带副作用轨迹（高风险）")
    parser.add_argument("--promote-failure", action="store_true", help="失败报告提升为回归用例")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument("--gate", action="store_true", help="失败时返回 2（CI/发版门禁）")
    args = parser.parse_args(argv)
    workspace = Path(args.workspace).expanduser().resolve()
    if args.list:
        paths = list_replay_fixtures(workspace)
        payload = {"schema": "replay-fixture-list-v1", "fixtures": [str(path) for path in paths]}
        print(json.dumps(payload, ensure_ascii=False, indent=2) if args.json else "\n".join(str(p) for p in paths))
        return 0
    harness = ReplayHarness()
    fixture: dict[str, object] | None = None
    saved_info: dict[str, object] | None = None
    if args.events:
        try:
            events = _load_events_file(Path(args.events))
            fixture = build_replay_fixture(
                events, fixture_id=args.fixture_id, task=args.task,
                allow_unsafe_replay=bool(args.allow_unsafe_replay))
            if args.save_fixture:
                saved_info = save_replay_fixture(workspace, fixture)
        except ReplayFixtureError as exc:
            blocked: dict[str, object] = {"schema": REPLAY_REPORT_SCHEMA, "passed": False,
                                          "verdict": "blocked", "error": f"{exc.code}: {exc}"}
            print(json.dumps(blocked, ensure_ascii=False, indent=2) if args.json else str(exc))
            return 2 if args.gate else 1
    elif args.fixture:
        try:
            fixture = load_replay_fixture(Path(args.fixture))
        except (OSError, json.JSONDecodeError, ReplayFixtureError) as exc:
            print(str(exc), file=sys.stderr)
            return 2 if args.gate else 1
    if args.run_all:
        paths = list_replay_fixtures(workspace)
        loaded: list[dict[str, object]] = []
        for path in paths:
            try:
                loaded.append(load_replay_fixture(path))
            except (OSError, json.JSONDecodeError, ReplayFixtureError) as exc:
                loaded.append({"schema": REPLAY_FIXTURE_SCHEMA, "fixture_id": path.stem,
                               "fixture_digest": "", "replay_safety": {"replay_safe": False},
                               "error": str(exc)})
        report: dict[str, object] = run_replay_gate(loaded, harness=harness)
        if args.save_fixture:
            layout = WorkspaceLayout.for_workspace(workspace)
            target = layout.observability / "replay-harness" / "latest-gate.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        else:
            print(f"Replay gate: passed={report.get('passed')} fixtures={report.get('fixture_count')} failures={report.get('failures')}")
        return (0 if report.get("passed") else (2 if args.gate else 1))
    if fixture is None:
        parser.print_help()
        return 0
    report = harness.replay(fixture)
    if saved_info is not None:
        report["saved"] = saved_info
    if args.promote_failure and not report.get("passed"):
        promotion = promote_replay_failure(fixture, report)
        report["regression_promotion"] = promotion
        if args.save_fixture:
            report["regression_saved"] = save_replay_regression_case(workspace, promotion)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    else:
        print(_text_report(report))
    return 0 if report.get("passed") else (2 if args.gate else 1)


if __name__ == "__main__":
    sys.exit(main())
