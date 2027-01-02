"""Offline Judge regression benchmark (derived, advisory, never blocking)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Mapping, Sequence

from krelcode.state.session.judge_eval import (
    build_regression_corpus,
    evaluate_judge_on_regression_cases,
)


def _text_report(report: Mapping[str, object]) -> str:
    raw_lift = report.get("lift")
    lift = raw_lift if isinstance(raw_lift, Mapping) else {}
    raw_gate = report.get("quality_gate")
    gate = raw_gate if isinstance(raw_gate, Mapping) else {}
    lines = [
        "Krelcode Judge Regression Benchmark",
        f"cases: {report.get('case_count', 0)} · skipped: {report.get('skipped_count', 0)}",
        f"verdict: {report.get('verdict', 'unknown')} · judge_helps={report.get('judge_helps')}",
        "lift: " + ", ".join(f"{key}={value}" for key, value in lift.items()),
        f"quality_gate_passed={gate.get('passed')} warnings={gate.get('warnings', [])}",
        "advisory_only=true · blocking=false · deterministic_verdicts_unchanged=true",
    ]
    quality = report.get("quality")
    if isinstance(quality, Mapping):
        lines.append(
            f"corpus: labeled={quality.get('labeled_count', 0)}/{quality.get('case_count', 0)} "
            f"trajectory={quality.get('trajectory_case_count', 0)}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="krelcode benchmark judge",
        description="Evaluate Judge lift against labeled Krelcode regression trajectories.")
    parser.add_argument("--workspace", default=".", help="工作区根目录")
    parser.add_argument("--provider", default="rubric",
                        help="offline provider spec: rubric / strict-rubric")
    parser.add_argument("--prompt-version", default="",
                        help="override prompt version for audit/cache binding")
    parser.add_argument("--recorded-only", action="store_true",
                        help="only evaluate stored judge_report findings")
    parser.add_argument("--corpus-only", action="store_true",
                        help="only print regression corpus quality summary")
    parser.add_argument("--json", action="store_true", help="output machine-readable JSON")
    parser.add_argument("--gate", action="store_true",
                        help="exit 2 when corpus quality gate fails")
    parser.add_argument("--require-lift", action="store_true",
                        help="exit 3 when Judge does not improve over baseline")
    args = parser.parse_args(argv)
    workspace = Path(args.workspace).expanduser().resolve()
    if args.corpus_only:
        result: dict[str, object] = build_regression_corpus(workspace)
    else:
        result = evaluate_judge_on_regression_cases(
            workspace, provider_spec=args.provider or None,
            prompt_version=args.prompt_version or None,
            use_recorded=not args.recorded_only)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    elif args.corpus_only:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        print(_text_report(result))
    if args.gate:
        raw_gate = result.get("quality_gate")
        gate_map = raw_gate if isinstance(raw_gate, Mapping) else {}
        if not gate_map.get("passed"):
            return 2
    if args.require_lift and not bool(result.get("judge_helps")):
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
