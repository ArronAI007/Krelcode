"""Regression corpus, human/auto labels and Judge lift evaluation.

This module owns *derived* evaluation data only.  Judge output is advisory:
it never mutates canonical events, deterministic diagnosis verdicts or repair
validation results, and it never runs inside the synchronous turn loop.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from krelcode.core.layout import WorkspaceLayout
from krelcode.core.redact import redact_obvious_secrets

if TYPE_CHECKING:
    from .judge import JudgeProvider

REGRESSION_CASE_SCHEMA = "regression-case-v1"
REGRESSION_CORPUS_SCHEMA = "regression-corpus-v1"
JUDGE_EVAL_SCHEMA = "judge-regression-eval-v1"
ALLOWED_TRAJECTORY_PAYLOAD_KEYS = frozenset({
    "is_error", "error", "error_kind", "error_category", "outcome", "termination",
    "status", "decision", "reason", "step", "attempt_index", "model", "provider",
    "tool_name", "passed", "failure_class", "strategy", "retryable", "command",
    "exit_code", "path", "accepted", "verdict", "final_status",
})


def _seq(event: Mapping[str, object]) -> int:
    value = event.get("sequence")
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(str(value or 0))
    except ValueError:
        return 0


def _scrub_text(value: str, max_chars: int = 200) -> str:
    return redact_obvious_secrets(value)[:max_chars]


def project_failure_trajectory(
    events: Sequence[Mapping[str, object]],
    *,
    max_events: int = 200,
    max_payload_chars: int = 200,
) -> list[dict[str, object]]:
    """Project real event trajectories into a scrubbed, bounded evidence list."""
    ordered = sorted((e for e in events if isinstance(e, Mapping)), key=_seq)
    limit = max(1, int(max_events))
    if len(ordered) > limit:
        head = min(20, limit // 4)
        ordered = ordered[:head] + ordered[-(limit - head):]
    rows: list[dict[str, object]] = []
    for index, event in enumerate(ordered, start=1):
        seq = _seq(event)
        span = str(event.get("span_id") or "")
        event_id = str(event.get("event_id") or "")
        raw_payload = event.get("payload")
        payload: Mapping[str, Any] = raw_payload if isinstance(raw_payload, Mapping) else {}
        projected: dict[str, object] = {}
        for key in sorted(ALLOWED_TRAJECTORY_PAYLOAD_KEYS):
            if key not in payload:
                continue
            value = payload.get(key)
            if isinstance(value, str):
                projected[key] = _scrub_text(value, max_payload_chars)
            elif isinstance(value, (int, float, bool)) or value is None:
                projected[key] = value
        refs = [f"seq:{seq}"] if seq else []
        if span:
            refs.append(f"span:{span}")
        if event_id:
            refs.append(f"event:{event_id}")
        row: dict[str, object] = {
            "step": index, "sequence": seq,
            "kind": str(event.get("kind") or ""),
            "name": str(event.get("name") or ""),
            "span_id": span, "parent_span_id": str(event.get("parent_span_id") or ""),
            "event_id": event_id, "payload": projected, "evidence_refs": refs,
        }
        timestamp = event.get("timestamp")
        if isinstance(timestamp, (int, float)):
            row["timestamp"] = timestamp
        rows.append(row)
    return rows


def _critical_from_diagnosis(diagnosis: Mapping[str, object]) -> Mapping[str, Any]:
    critical = diagnosis.get("critical")
    return critical if isinstance(critical, Mapping) else {}


def derive_labels(diagnosis: Mapping[str, object]) -> dict[str, object]:
    """Auto-label a case from deterministic diagnosis; humans may override."""
    critical = _critical_from_diagnosis(diagnosis)
    mode = str(critical.get("mode") or "")
    return {
        "expected_mode": mode,
        "expected_sequence": critical.get("sequence"),
        "expected_span_id": str(critical.get("span_id") or ""),
        "source": "diagnosis_critical" if mode else "unlabeled",
        "annotated": bool(mode),
        "annotated_by": "system" if mode else "",
        "annotated_at": time.time() if mode else None,
        "notes": "",
    }


def build_regression_case_record(
    *,
    run_id: str,
    events: Sequence[Mapping[str, object]],
    diagnosis: Mapping[str, object],
    case_id: str = "",
    failure_bundle: Mapping[str, object] | None = None,
    view: Mapping[str, object] | None = None,
    max_events: int = 200,
) -> dict[str, object]:
    """Build a scrubbed regression case with trajectory and labels."""
    digest = hashlib.sha256(json.dumps(
        diagnosis, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()[:12]
    safe_run = "".join(ch for ch in str(run_id or "") if ch.isalnum() or ch in "-_.").strip(".") or "run"
    resolved_id = case_id or f"case-{safe_run}-{digest}"
    trajectory = project_failure_trajectory(events, max_events=max_events)
    labels = derive_labels(diagnosis)
    quality = {
        "trajectory_events": len(trajectory),
        "truncated": len([e for e in events if isinstance(e, Mapping)]) > len(trajectory),
        "labeled": bool(labels.get("annotated")),
        "has_evidence_refs": all(bool(row["evidence_refs"]) for row in trajectory),
    }
    record: dict[str, object] = {
        "schema": REGRESSION_CASE_SCHEMA,
        "case_id": resolved_id,
        "created_at": time.time(),
        "run_id": run_id,
        "diagnosis": dict(diagnosis),
        "labels": labels,
        "trajectory": trajectory,
        "quality": quality,
        "view": dict(view) if isinstance(view, Mapping) else {
            "view_kind": "lossy", "schema_version": REGRESSION_CASE_SCHEMA,
            "source": "observability_events", "canonical_source": "observability_events",
            "derived": True, "lossy": True, "authoritative": False,
            "truncated": bool(quality["truncated"]),
            "event_count": len([e for e in events if isinstance(e, Mapping)]),
            "event_cursor": _seq(events[-1]) if events else 0,
            "filters": {"run_id": run_id, "scrubbed": True},
        },
    }
    if failure_bundle is not None:
        record["failure_bundle"] = dict(failure_bundle)
    return record


def write_regression_case(workspace_root: Path, record: Mapping[str, object]) -> dict[str, object]:
    layout = WorkspaceLayout.for_workspace(Path(workspace_root))
    directory = layout.observability / "regression-cases"
    directory.mkdir(parents=True, exist_ok=True)
    case_id = str(record.get("case_id") or "")
    if not case_id:
        raise ValueError("regression case 缺少 case_id")
    safe = "".join(ch for ch in case_id if ch.isalnum() or ch in "-_.").strip(".") or "case"
    path = directory / f"{safe}.json"
    payload = json.dumps(dict(record), ensure_ascii=False, indent=2, default=str)
    tmp = path.with_name(path.name + f".tmp-{time.time_ns()}")
    tmp.write_text(payload, encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(path)
    return {"case_id": case_id, "path": str(path), "schema": REGRESSION_CASE_SCHEMA,
            "view": record.get("view", {})}


def load_regression_cases(workspace_root: Path) -> list[dict[str, object]]:
    layout = WorkspaceLayout.for_workspace(Path(workspace_root))
    directory = layout.observability / "regression-cases"
    records: list[dict[str, object]] = []
    for path in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(raw, Mapping):
            continue
        record = dict(raw)
        record["_path"] = str(path)
        records.append(record)
    return records


def _labels_for_case(record: Mapping[str, object]) -> dict[str, object]:
    labels = record.get("labels")
    label_map = labels if isinstance(labels, Mapping) else {}
    mode = str(label_map.get("expected_mode") or "")
    seq = label_map.get("expected_sequence")
    span = str(label_map.get("expected_span_id") or "")
    if not mode:
        diagnosis = record.get("diagnosis")
        diag_map = diagnosis if isinstance(diagnosis, Mapping) else {}
        critical = _critical_from_diagnosis(diag_map)
        mode = str(critical.get("mode") or "")
        seq = critical.get("sequence")
        span = str(critical.get("span_id") or "")
    return {
        "case_id": str(record.get("case_id") or ""),
        "expected_mode": mode, "expected_sequence": seq, "expected_span_id": span,
        "labeled": bool(label_map.get("annotated") and mode),
        "source": str(label_map.get("source") or ("diagnosis_critical" if mode else "unlabeled")),
    }


def annotate_regression_case(
    workspace_root: Path,
    case_id: str,
    expected_mode: str,
    expected_sequence: int | None = None,
    expected_span_id: str = "",
    *,
    annotator: str = "",
    notes: str = "",
) -> dict[str, object]:
    """Apply a human label override to an existing scrubbed case file."""
    mode = str(expected_mode or "").strip()
    if not mode:
        raise ValueError("expected_mode 不能为空")
    layout = WorkspaceLayout.for_workspace(Path(workspace_root))
    directory = layout.observability / "regression-cases"
    safe = "".join(ch for ch in case_id if ch.isalnum() or ch in "-_.").strip(".") or "case"
    path = directory / f"{safe}.json"
    if not path.is_file():
        raise ValueError(f"regression case 不存在: {case_id}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError("regression case 格式无效")
    record = dict(raw)
    record["labels"] = {
        "expected_mode": mode, "expected_sequence": expected_sequence,
        "expected_span_id": str(expected_span_id or ""), "source": "human",
        "annotated": True, "annotated_by": str(annotator or "human"),
        "annotated_at": time.time(), "notes": str(notes or "")[:500],
    }
    raw_quality = record.get("quality")
    quality = dict(raw_quality) if isinstance(raw_quality, Mapping) else {}
    quality["labeled"] = True
    record["quality"] = quality
    written = write_regression_case(workspace_root, record)
    return {"case_id": case_id, "labels": record["labels"], "path": written["path"],
            "schema": REGRESSION_CASE_SCHEMA}


def build_regression_corpus(workspace_root: Path) -> dict[str, object]:
    """Summarize corpus quality and label/trajectory coverage."""
    records = load_regression_cases(workspace_root)
    rows: list[dict[str, object]] = []
    modes: dict[str, int] = {}
    labeled = human = with_trajectory = 0
    total_events = 0
    for record in records:
        labels = _labels_for_case(record)
        trajectory = record.get("trajectory")
        trajectory_rows = trajectory if isinstance(trajectory, list) else []
        has_trajectory = bool(trajectory_rows)
        mode = str(labels["expected_mode"])
        if mode:
            labeled += 1
            modes[mode] = modes.get(mode, 0) + 1
        if labels["source"] == "human" and labels["labeled"]:
            human += 1
        if has_trajectory:
            with_trajectory += 1
            total_events += len(trajectory_rows)
        rows.append({
            "case_id": labels["case_id"], "run_id": str(record.get("run_id") or ""),
            "expected_mode": mode, "expected_sequence": labels["expected_sequence"],
            "source": labels["source"], "labeled": labels["labeled"],
            "trajectory_events": len(trajectory_rows),
            "has_judge_report": isinstance(record.get("judge_report"), Mapping),
        })
    count = len(records)
    return {
        "schema": REGRESSION_CORPUS_SCHEMA,
        "case_count": count, "labeled_count": labeled, "human_labeled_count": human,
        "trajectory_case_count": with_trajectory,
        "label_coverage": round(labeled / count, 4) if count else 0.0,
        "trajectory_coverage": round(with_trajectory / count, 4) if count else 0.0,
        "mean_trajectory_events": round(total_events / with_trajectory, 2) if with_trajectory else 0.0,
        "modes": dict(sorted(modes.items())),
        "cases": rows,
        "view": {"view_kind": "derived", "schema_version": REGRESSION_CORPUS_SCHEMA,
                 "source": "regression_cases", "canonical_source": "observability_events",
                 "derived": True, "lossy": True, "authoritative": False,
                 "truncated": False, "event_cursor": 0, "event_count": count,
                 "filters": {"source": "regression-case-v1"}},
    }


def _prediction_from_report(case_id: str, report: Mapping[str, object]) -> dict[str, object]:
    raw_findings = report.get("findings")
    findings = [dict(f) for f in raw_findings if isinstance(f, Mapping)] if isinstance(raw_findings, list) else []
    raw_ranked = report.get("ranked_root_causes")
    ranked = [r for r in raw_ranked if isinstance(r, Mapping)] if isinstance(raw_ranked, list) else []
    if ranked:
        top = ranked[0]
        findings = [{
            "mode": str(top.get("mode") or ""), "sequence": top.get("sequence"),
            "span_id": str(top.get("span_id") or ""),
            "confidence": top.get("confidence", 0.5),
            "evidence_refs": list(top.get("evidence_refs") or []) if isinstance(top.get("evidence_refs"), list) else [],
        }] + findings
    return {"case_id": case_id, "findings": findings}


def load_calibration_from_regression_cases(
    workspace_root: Path,
    predictions: Sequence[Mapping[str, object]] = (),
) -> dict[str, object]:
    """Build calibration cases from saved scrubbed regression cases."""
    from .judge_scoring import evaluate_judge_predictions
    records = load_regression_cases(workspace_root)
    cases: list[dict[str, object]] = []
    predictions_list: list[dict[str, object]] = [dict(p) for p in predictions if isinstance(p, Mapping)]
    by_id = {str(p.get("case_id") or ""): p for p in predictions_list}
    for record in records:
        labels = _labels_for_case(record)
        case_id = str(labels["case_id"] or "")
        if not labels["expected_mode"] or not case_id:
            continue
        cases.append({"case_id": case_id, "expected_mode": labels["expected_mode"],
                      "expected_sequence": labels["expected_sequence"]})
        if case_id in by_id:
            continue
        raw_judge = record.get("judge_report")
        judge = raw_judge if isinstance(raw_judge, Mapping) else None
        if judge is not None:
            predictions_list.append(_prediction_from_report(case_id, judge))
    report = evaluate_judge_predictions(cases, predictions_list)
    corpus = build_regression_corpus(workspace_root)
    report["source"] = "regression_cases"
    report["case_source"] = ".krelcode/observability/regression-cases"
    report["corpus_quality"] = {key: corpus[key] for key in (
        "case_count", "labeled_count", "human_labeled_count",
        "trajectory_case_count", "label_coverage", "trajectory_coverage")}
    return report


def _events_from_trajectory(record: Mapping[str, object]) -> list[dict[str, object]]:
    raw_trajectory = record.get("trajectory")
    rows = raw_trajectory if isinstance(raw_trajectory, list) else []
    events: list[dict[str, object]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        raw_payload = row.get("payload")
        events.append({
            "run_id": str(record.get("run_id") or ""),
            "sequence": row.get("sequence", 0),
            "event_id": row.get("event_id", ""),
            "kind": row.get("kind", ""), "name": row.get("name", ""),
            "span_id": row.get("span_id", ""), "parent_span_id": row.get("parent_span_id", ""),
            "timestamp": row.get("timestamp", 0.0),
            "payload": dict(raw_payload) if isinstance(raw_payload, Mapping) else {},
        })
    return events


def evaluate_judge_on_regression_cases(
    workspace_root: Path,
    *,
    provider: "JudgeProvider | None" = None,
    provider_spec: str | None = None,
    prompt_version: str | None = None,
    max_calls_per_run: int = 100,
    timeout_seconds: float = 5.0,
    use_recorded: bool = True,
) -> dict[str, object]:
    """Compare deterministic baseline root cause with Judge on labeled cases."""
    from .judge import DiagnosisJudgeService, JudgeError
    from .judge_scoring import evaluate_judge_predictions
    records = load_regression_cases(workspace_root)
    corpus = build_regression_corpus(workspace_root)
    service: DiagnosisJudgeService | None = None
    if provider is not None or provider_spec is not None:
        service = DiagnosisJudgeService(
            workspace_root, enabled=True, provider=provider,
            provider_spec=provider_spec, prompt_version=prompt_version,
            max_calls_per_run=max_calls_per_run, timeout_seconds=timeout_seconds)
    elif not use_recorded:
        service = DiagnosisJudgeService(
            workspace_root, enabled=True, provider_spec=provider_spec or "rubric",
            prompt_version=prompt_version, max_calls_per_run=max_calls_per_run,
            timeout_seconds=timeout_seconds)
    cases: list[dict[str, object]] = []
    baseline_preds: list[dict[str, object]] = []
    judge_preds: list[dict[str, object]] = []
    skipped: list[dict[str, object]] = []
    recorded = generated = 0
    for record in records:
        labels = _labels_for_case(record)
        case_id = str(labels["case_id"] or "")
        if not case_id or not labels["expected_mode"]:
            skipped.append({"case_id": case_id, "reason": "unlabeled"})
            continue
        cases.append({"case_id": case_id, "expected_mode": labels["expected_mode"],
                      "expected_sequence": labels["expected_sequence"]})
        diagnosis = record.get("diagnosis")
        diag_map = diagnosis if isinstance(diagnosis, Mapping) else {}
        critical = _critical_from_diagnosis(diag_map)
        baseline_findings: list[dict[str, object]] = []
        if critical.get("mode"):
            baseline_findings.append({
                "mode": str(critical.get("mode")), "sequence": critical.get("sequence"),
                "confidence": 1.0,
                "evidence_refs": [f"seq:{critical.get('sequence')}"] if critical.get("sequence") is not None else [],
            })
        baseline_preds.append({"case_id": case_id, "findings": baseline_findings})
        report: Mapping[str, object] | None = None
        raw_recorded = record.get("judge_report")
        if use_recorded and isinstance(raw_recorded, Mapping):
            report = raw_recorded; recorded += 1
        elif service is not None:
            events = _events_from_trajectory(record)
            if not events:
                skipped.append({"case_id": case_id, "reason": "missing_trajectory"})
                continue
            try:
                report = service.judge_run(
                    str(record.get("run_id") or case_id), events,
                    diagnosis=diag_map, force=True)
                generated += 1
            except JudgeError as exc:
                skipped.append({"case_id": case_id, "reason": f"judge_error:{exc.code}"})
                continue
        if report is None:
            skipped.append({"case_id": case_id, "reason": "missing_judge_report"})
            judge_preds.append({"case_id": case_id, "findings": []})
            continue
        judge_preds.append(_prediction_from_report(case_id, report))
    baseline = evaluate_judge_predictions(cases, baseline_preds)
    judge = evaluate_judge_predictions(cases, judge_preds)
    metric_keys = ("exact_accuracy", "mode_accuracy", "step_accuracy", "precision", "recall", "f1")
    lift = {key: round(float(str(judge.get(key) or 0)) - float(str(baseline.get(key) or 0)), 4)
            for key in metric_keys}
    raw_baseline_cases = baseline.get("cases")
    raw_judge_cases = judge.get("cases")
    baseline_rows = ({str(row.get("case_id")): row for row in raw_baseline_cases if isinstance(row, Mapping)}
                     if isinstance(raw_baseline_cases, list) else {})
    judge_rows = ({str(row.get("case_id")): row for row in raw_judge_cases if isinstance(row, Mapping)}
                  if isinstance(raw_judge_cases, list) else {})
    improved = [cid for cid in judge_rows
                if bool(judge_rows[cid].get("exact")) and not bool(baseline_rows.get(cid, {}).get("exact"))]
    regressed = [cid for cid in judge_rows
                 if bool(baseline_rows.get(cid, {}).get("exact")) and not bool(judge_rows[cid].get("exact"))]
    positive = lift["exact_accuracy"] > 0 or (lift["exact_accuracy"] == 0 and lift["mode_accuracy"] > 0)
    negative = lift["exact_accuracy"] < 0 or (lift["exact_accuracy"] == 0 and lift["mode_accuracy"] < 0)
    verdict = "judge_improves" if positive and not negative else "judge_regresses" if negative else "no_lift"
    warnings: list[str] = []
    if len(cases) < 10:
        warnings.append("small_sample")
    if float(str(corpus.get("label_coverage") or 0)) < 1.0:
        warnings.append("unlabeled_cases_present")
    if float(str(corpus.get("trajectory_coverage") or 0)) < 1.0:
        warnings.append("missing_trajectory_cases")
    return {
        "schema": JUDGE_EVAL_SCHEMA,
        "case_count": len(cases), "skipped_count": len(skipped), "skipped": skipped,
        "recorded_judge_reports": recorded, "generated_judge_reports": generated,
        "baseline": baseline, "judge": judge, "lift": lift,
        "improved_cases": improved, "regressed_cases": regressed,
        "verdict": verdict, "judge_helps": bool(positive and not negative),
        "quality": corpus,
        "quality_gate": {"minimum_cases": 10, "passed": not warnings, "warnings": warnings},
        "blocking": False, "can_block_repair": False,
        "authority_scope": "advisory_only", "deterministic_verdicts_unchanged": True,
        "provenance": {"authoritative": False, "derived": True, "lossy": True,
                       "synthesized": False, "source": "regression_cases"},
        "view": {"view_kind": "derived", "schema_version": JUDGE_EVAL_SCHEMA,
                 "source": "judge_regression_evaluation",
                 "canonical_source": "observability_events",
                 "derived": True, "lossy": True, "authoritative": False,
                 "non_blocking": True, "truncated": False, "event_cursor": 0,
                 "event_count": len(cases), "filters": {"use_recorded": use_recorded}},
    }
