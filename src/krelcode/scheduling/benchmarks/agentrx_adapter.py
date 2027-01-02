"""AgentRx-style benchmark adapter for Krelcode observability trajectories.

This is an offline evidence-format mapping, not a runtime framework and not a
dependency of the agent turn loop.  All output is derived, lossy and
non-authoritative.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from krelcode.core.layout import WorkspaceLayout
from krelcode.state.session.judge_eval import (
    build_regression_corpus,
    load_regression_cases,
    project_failure_trajectory,
)

AGENTRX_SCHEMA = "agentrx-case-v1"
AGENTRX_CORPUS_SCHEMA = "agentrx-corpus-v1"
AGENTRX_ADAPTER_VERSION = "agentrx-adapter-v1"
_EVENT_KIND_ROLES = {
    "run": "system", "model": "assistant", "tool": "tool",
    "approval": "guardrail", "security": "guardrail",
    "guardrail": "guardrail", "memory": "memory", "retrieval": "retrieval",
    "context": "system", "step": "agent", "plan": "agent",
}


def _step_from_row(index: int, row: Mapping[str, object]) -> dict[str, object]:
    kind = str(row.get("kind") or "")
    payload = row.get("payload")
    payload_map = dict(payload) if isinstance(payload, Mapping) else {}
    name = str(row.get("name") or "")
    raw_refs = row.get("evidence_refs")
    refs = [str(item) for item in raw_refs] if isinstance(raw_refs, list) else []
    return {
        "step": int(str(row.get("step") or index)),
        "step_id": f"step-{row.get('sequence', index)}",
        "event": name,
        "kind": kind,
        "role": _EVENT_KIND_ROLES.get(kind, "agent"),
        "action": {"name": name, "kind": kind},
        "observation": payload_map,
        "evidence_refs": refs,
        "span_id": str(row.get("span_id") or ""),
    }


def _constraints_from_diagnosis(diagnosis: Mapping[str, object]) -> list[dict[str, object]]:
    raw = diagnosis.get("constraint_checks")
    checks = raw if isinstance(raw, list) else []
    rows: list[dict[str, object]] = []
    for check in checks:
        if not isinstance(check, Mapping):
            continue
        rows.append({
            "constraint_id": str(check.get("constraint_id") or ""),
            "verdict": str(check.get("verdict") or "unknown"),
            "evidence": list(check.get("evidence") or []) if isinstance(check.get("evidence"), list) else [],
            "detail": str(check.get("detail") or "")[:300],
        })
    return rows


def _expected_from_record(record: Mapping[str, object], diagnosis: Mapping[str, object]) -> dict[str, object]:
    labels = record.get("labels")
    label_map = labels if isinstance(labels, Mapping) else {}
    critical = diagnosis.get("critical")
    critical_map = critical if isinstance(critical, Mapping) else {}
    mode = str(label_map.get("expected_mode") or critical_map.get("mode") or "")
    sequence = label_map.get("expected_sequence", critical_map.get("sequence"))
    span = str(label_map.get("expected_span_id") or critical_map.get("span_id") or "")
    return {"mode": mode, "sequence": sequence, "span_id": span,
            "source": str(label_map.get("source") or ("diagnosis_critical" if mode else "unlabeled"))}


def to_agentrx_case(record: Mapping[str, object]) -> dict[str, object]:
    """Map one Krelcode regression case/trajectory into AgentRx evidence shape."""
    raw_diag = record.get("diagnosis")
    diagnosis = raw_diag if isinstance(raw_diag, Mapping) else {}
    raw_trajectory = record.get("trajectory")
    trajectory_rows = raw_trajectory if isinstance(raw_trajectory, list) else []
    if not trajectory_rows:
        raw_events = record.get("events")
        if isinstance(raw_events, list):
            trajectory_rows = project_failure_trajectory([e for e in raw_events if isinstance(e, Mapping)])
    trajectory = [_step_from_row(index, row) for index, row in enumerate(trajectory_rows, start=1)
                  if isinstance(row, Mapping)]
    case_id = str(record.get("case_id") or "case")
    run_id = str(record.get("run_id") or "")
    expected = _expected_from_record(record, diagnosis)
    critical = diagnosis.get("critical")
    symptoms = diagnosis.get("symptoms")
    return {
        "schema": AGENTRX_SCHEMA,
        "adapter_version": AGENTRX_ADAPTER_VERSION,
        "case_id": case_id,
        "run_id": run_id,
        "trajectory": trajectory,
        "constraints": _constraints_from_diagnosis(diagnosis),
        "expected_root_cause": expected,
        "diagnosis_summary": {
            "critical": critical if isinstance(critical, Mapping) else {},
            "symptoms": list(symptoms[:8]) if isinstance(symptoms, list) else [],
        },
        "provenance": {
            "authoritative": False, "derived": True, "lossy": True,
            "source": "krelcode_observability_events",
            "adapter_version": AGENTRX_ADAPTER_VERSION,
        },
        "view": {
            "view_kind": "derived", "schema_version": AGENTRX_SCHEMA,
            "source": "agentrx_adapter", "canonical_source": "observability_events",
            "derived": True, "lossy": True, "authoritative": False,
            "truncated": False, "event_cursor": 0, "event_count": len(trajectory),
            "filters": {"case_id": case_id, "adapter_version": AGENTRX_ADAPTER_VERSION},
        },
    }


def build_agentrx_corpus(workspace_root: Path) -> dict[str, object]:
    records = load_regression_cases(workspace_root)
    cases = [to_agentrx_case(record) for record in records]
    total_steps = 0
    for case in cases:
        raw_steps = case.get("trajectory")
        if isinstance(raw_steps, list):
            total_steps += len(raw_steps)
    quality = build_regression_corpus(workspace_root)
    return {
        "schema": AGENTRX_CORPUS_SCHEMA,
        "adapter_version": AGENTRX_ADAPTER_VERSION,
        "case_count": len(cases),
        "trajectory_steps": total_steps,
        "cases": cases,
        "quality": quality,
        "provenance": {"authoritative": False, "derived": True, "lossy": True,
                       "adapter_version": AGENTRX_ADAPTER_VERSION},
        "view": {"view_kind": "derived", "schema_version": AGENTRX_CORPUS_SCHEMA,
                 "source": "agentrx_adapter", "canonical_source": "observability_events",
                 "derived": True, "lossy": True, "authoritative": False,
                 "truncated": False, "event_cursor": 0, "event_count": len(cases),
                 "filters": {"adapter_version": AGENTRX_ADAPTER_VERSION}},
    }


def export_agentrx_corpus(workspace_root: Path, output_path: Path | None = None) -> dict[str, object]:
    corpus = build_agentrx_corpus(workspace_root)
    layout = WorkspaceLayout.for_workspace(Path(workspace_root))
    target = Path(output_path).expanduser() if output_path is not None else layout.observability / "agentrx" / "cases.jsonl"
    target.parent.mkdir(parents=True, exist_ok=True)
    raw_cases = corpus.get("cases")
    case_list = [case for case in raw_cases if isinstance(case, Mapping)] if isinstance(raw_cases, list) else []
    lines = [json.dumps(case, ensure_ascii=False, sort_keys=True, default=str) for case in case_list]
    tmp = target.with_name(target.name + f".tmp-{time.time_ns()}")
    tmp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(target)
    return {"schema": AGENTRX_CORPUS_SCHEMA, "adapter_version": AGENTRX_ADAPTER_VERSION,
            "case_count": corpus["case_count"], "trajectory_steps": corpus["trajectory_steps"],
            "path": str(target), "quality": corpus["quality"], "view": corpus["view"]}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="krelcode benchmark agentrx",
        description="Export Krelcode regression trajectories in AgentRx evidence format.")
    parser.add_argument("--workspace", default=".", help="工作区根目录")
    parser.add_argument("--output", default="", help="output JSONL path (default .krelcode/observability/agentrx/cases.jsonl)")
    parser.add_argument("--json", action="store_true", help="output machine-readable JSON")
    args = parser.parse_args(argv)
    workspace = Path(args.workspace).expanduser().resolve()
    output = Path(args.output).expanduser() if args.output else None
    result = export_agentrx_corpus(workspace, output)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        print(f"Krelcode AgentRx Adapter {AGENTRX_ADAPTER_VERSION}")
        print(f"cases: {result['case_count']} · trajectory_steps: {result['trajectory_steps']}")
        print(f"output: {result['path']}")
        print("derived/lossy/non-authoritative=true")
    return 0


if __name__ == "__main__":
    sys.exit(main())
