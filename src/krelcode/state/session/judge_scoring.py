"""Judge calibration metrics and deterministic constraint validation.

Pure functions over labeled cases/events; Judge output never becomes
authoritative, and proposed constraints are verified deterministically here.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence


def _jc_num(value: object) -> float | None:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def evaluate_judge_predictions(
    cases: Sequence[Mapping[str, object]],
    predictions: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    """Compare Judge predictions against labeled cases (mode/step/evidence)."""
    pred_by_id = {str(item.get("case_id") or ""): item for item in predictions if isinstance(item, Mapping)}
    rows: list[dict[str, object]] = []
    tp = fp = fn = 0; exact = mode_ok = step_ok = 0; grounded = 0; total_findings = 0
    bins = {label: [0, 0] for label in ("0.0-0.2", "0.2-0.4", "0.4-0.6", "0.6-0.8", "0.8-1.0")}
    mode_counts: dict[str, dict[str, int]] = {}
    for case in cases:
        if not isinstance(case, Mapping): continue
        cid = str(case.get("case_id") or "")
        expected_mode = str(case.get("expected_mode") or "")
        expected_seq = case.get("expected_sequence", case.get("expected_step"))
        expected_num = _jc_num(expected_seq)
        pred = pred_by_id.get(cid, {})
        raw_findings = pred.get("findings")
        findings = [f for f in raw_findings if isinstance(f, Mapping)] if isinstance(raw_findings, list) else []
        top = findings[0] if findings else {}
        predicted_mode = str(top.get("mode") or pred.get("mode") or "")
        predicted_num = _jc_num(top.get("sequence", pred.get("sequence", pred.get("step"))))
        m_ok = bool(expected_mode and predicted_mode == expected_mode)
        s_ok = expected_num is None or (predicted_num is not None and predicted_num == expected_num)
        correct = bool(m_ok and s_ok)
        mode_ok += int(m_ok); step_ok += int(s_ok); exact += int(correct)
        if predicted_mode and expected_mode:
            if predicted_mode == expected_mode: tp += 1
            else: fp += 1
        if expected_mode and not m_ok: fn += 1
        stats = mode_counts.setdefault(expected_mode or "unknown", {"expected": 0, "correct": 0})
        stats["expected"] += 1; stats["correct"] += int(m_ok)
        for finding in findings:
            total_findings += 1
            refs = finding.get("evidence_refs")
            if isinstance(refs, list) and refs: grounded += 1
            conf = _jc_num(finding.get("confidence"))
            if conf is not None:
                conf = max(0.0, min(1.0, conf))
                label = "0.0-0.2" if conf < 0.2 else "0.2-0.4" if conf < 0.4 else "0.4-0.6" if conf < 0.6 else "0.6-0.8" if conf < 0.8 else "0.8-1.0"
                bins[label][0] += 1; bins[label][1] += int(correct)
        rows.append({"case_id": cid, "expected_mode": expected_mode, "predicted_mode": predicted_mode,
                     "expected_sequence": expected_num, "predicted_sequence": predicted_num,
                     "mode_correct": m_ok, "step_correct": s_ok, "exact": correct})
    n = len(rows)
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {
        "schema": "judge-calibration-v1",
        "case_count": n,
        "exact_accuracy": round(exact / n, 4) if n else 0.0,
        "mode_accuracy": round(mode_ok / n, 4) if n else 0.0,
        "step_accuracy": round(step_ok / n, 4) if n else 0.0,
        "precision": round(precision, 4), "recall": round(recall, 4), "f1": round(f1, 4),
        "true_positive": tp, "false_positive": fp, "false_negative": fn,
        "evidence_grounding_rate": round(grounded / total_findings, 4) if total_findings else 0.0,
        "confidence_bins": {label: {"count": count, "correct": ok, "accuracy": round(ok / count, 4) if count else 0.0}
                            for label, (count, ok) in bins.items()},
        "per_mode": {mode: {"expected": data["expected"], "correct": data["correct"],
                            "accuracy": round(data["correct"] / data["expected"], 4) if data["expected"] else 0.0}
                     for mode, data in sorted(mode_counts.items())},
        "cases": rows,
    }


def validate_judge_constraints(
    proposals: Sequence[Mapping[str, object]],
    events: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    """Deterministically verify Judge-proposed constraints against events."""
    ordered = sorted((e for e in events if isinstance(e, Mapping)),
                     key=lambda e: int(str(e.get("sequence") or 0) or 0))
    results: list[dict[str, object]] = []; rejected: list[dict[str, object]] = []
    for index, proposal in enumerate(proposals):
        if not isinstance(proposal, Mapping):
            rejected.append({"index": index, "reason": "invalid_proposal_shape"}); continue
        cid = str(proposal.get("constraint_id") or f"proposal-{index}")
        kind = str(proposal.get("kind") or "")
        raw_params = proposal.get("params")
        params: Mapping[str, Any] = raw_params if isinstance(raw_params, Mapping) else proposal
        target_name = str(params.get("event_name") or params.get("name") or "")
        matched: list[Mapping[str, object]] = []
        evidence: list[str] = []
        if kind in {"event_present", "event_absent", "field_equals", "field_not_contains", "numeric_bound", "tool_name_absent"}:
            for event in ordered:
                name = str(event.get("name") or "")
                raw_payload = event.get("payload")
                payload: Mapping[str, Any] = raw_payload if isinstance(raw_payload, Mapping) else {}
                ok_name = name == target_name
                if kind == "tool_name_absent":
                    raw_call = payload.get("tool_call")
                    call: Mapping[str, Any] = raw_call if isinstance(raw_call, Mapping) else {}
                    ok_name = str(call.get("name") or "") == str(params.get("tool_name") or target_name) and name in {"tool_call_started", "tool_call_completed"}
                if ok_name: matched.append(event)
            evidence = [f"seq:{event.get('sequence')}" for event in matched[:20]]
        if kind == "event_present":
            minimum = int(str(params.get("min_count") or 1))
            verdict = "passed" if len(matched) >= minimum else "violated"
            detail = f"{target_name} count={len(matched)} min={minimum}"
        elif kind == "event_absent":
            verdict = "passed" if not matched else "violated"
            detail = f"{target_name} count={len(matched)}"
        elif kind == "tool_name_absent":
            verdict = "passed" if not matched else "violated"
            detail = f"tool {params.get('tool_name') or target_name} count={len(matched)}"
        elif kind in {"field_equals", "field_not_contains", "numeric_bound"}:
            field = str(params.get("field") or "")
            if not target_name or not field:
                rejected.append({"constraint_id": cid, "reason": "missing_event_or_field"}); continue
            values = []
            for event in matched:
                raw_field = event.get("payload")
                field_payload: Mapping[str, Any] = raw_field if isinstance(raw_field, Mapping) else {}
                if field in field_payload: values.append(field_payload.get(field))
            if not values:
                verdict = "unknown"; detail = f"no recorded field {field} on {target_name}"
            elif kind == "field_equals":
                expected = params.get("value")
                verdict = "passed" if all(value == expected for value in values) else "violated"
                detail = f"field {field} values={values[:5]}"
            elif kind == "field_not_contains":
                needle = str(params.get("value") or "")
                verdict = "passed" if all(needle not in str(value) for value in values) else "violated"
                detail = f"field {field} contains forbidden {needle!r}: {any(needle in str(v) for v in values)}"
            else:
                lo = _jc_num(params.get("min")); hi = _jc_num(params.get("max"))
                numeric = [num for value in values if (num := _jc_num(value)) is not None]
                if not numeric:
                    verdict = "unknown"; detail = f"field {field} has no numeric values"
                else:
                    bad = [num for num in numeric if (lo is not None and num < lo) or (hi is not None and num > hi)]
                    verdict = "passed" if not bad else "violated"
                    detail = f"field {field} numeric out_of_bounds={bad[:5]}"
        else:
            rejected.append({"constraint_id": cid, "kind": kind, "reason": "unsupported_constraint_kind"}); continue
        results.append({"constraint_id": cid, "kind": kind, "verdict": verdict,
                        "evidence": evidence, "detail": detail,
                        "source": "judge_proposal_deterministic_validation"})
    summary = {v: sum(1 for item in results if item["verdict"] == v)
               for v in ("passed", "violated", "unknown")}
    return {"schema": "judge-constraint-validation-v1", "results": results,
            "rejected_constraints": rejected, "summary": summary,
            "authoritative": True, "view": {
                "view_kind": "derived", "schema_version": "judge-constraint-validation-v1",
                "source": "judge_constraint_validator", "canonical_source": "observability_events",
                "derived": True, "lossy": True, "authoritative": False,
                "truncated": False, "event_cursor": int(str(ordered[-1].get("sequence") or 0)) if ordered else 0,
                "event_count": len(ordered), "filters": {}}}
