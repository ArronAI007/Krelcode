"""HTTP action adapter for opt-in Judge diagnostics and regression labels."""

from __future__ import annotations

from pathlib import Path
from typing import Mapping, Sequence

from krelcode.state.session.checkpoint import aggregate_judge_reports
from krelcode.state.session.judge import (
    JudgeError,
    RubricJudgeProvider,
    StrictRubricJudgeProvider,
    run_parallel_judges,
)
from krelcode.state.session.judge_eval import (
    annotate_regression_case,
    load_calibration_from_regression_cases as load_judge_calibration_from_regression_cases,
)
from krelcode.state.session.judge_scoring import (
    evaluate_judge_predictions,
    validate_judge_constraints,
)

JUDGE_ACTIONS = frozenset({
    "judge", "judge_calibration", "multi_judge", "parallel_judge",
    "validate_judge_constraints", "annotate_regression",
})


def _records(value: object) -> list[Mapping[str, object]]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def dispatch_judge_action(
    workspace_root: Path,
    service: object,
    run_id: str,
    events: Sequence[Mapping[str, object]],
    *,
    action: str,
    body: Mapping[str, object],
    contract_map: Mapping[str, object] | None,
    judge_service: object | None,
) -> dict[str, object]:
    """Run one Judge action; disabled Judge is a visible, non-blocking error."""
    if action == "judge":
        if judge_service is None:
            raise JudgeError("judge 未启用（需显式 opt-in）", code="judge_disabled")
        diagnosis = getattr(service, "diagnose_run")(run_id, events, contract=contract_map)
        return dict(getattr(judge_service, "judge_run")(
            run_id, events, diagnosis=diagnosis, force=bool(body.get("force"))))
    if action == "judge_calibration":
        preds = _records(body.get("predictions"))
        if str(body.get("source") or "") == "regression_cases":
            return load_judge_calibration_from_regression_cases(workspace_root, preds)
        return evaluate_judge_predictions(_records(body.get("cases")), preds)
    if action == "multi_judge":
        return aggregate_judge_reports(run_id, _records(body.get("reports")))
    if action == "parallel_judge":
        if judge_service is None:
            raise JudgeError("judge 未启用（需显式 opt-in）", code="judge_disabled")
        diagnosis = getattr(service, "diagnose_run")(run_id, events, contract=contract_map)
        timeout = float(str(body.get("timeout_seconds") or getattr(judge_service, "timeout_seconds", 5.0)))
        return run_parallel_judges(
            workspace_root,
            [RubricJudgeProvider(), StrictRubricJudgeProvider()],
            run_id, events, diagnosis=diagnosis, timeout_seconds=timeout)
    if action == "validate_judge_constraints":
        return validate_judge_constraints(_records(body.get("proposals")), events)
    if action == "annotate_regression":
        case_id = str(body.get("case_id") or "")
        if not case_id:
            raise ValueError("annotate_regression 需要 case_id")
        sequence = body.get("expected_sequence")
        expected_seq = int(sequence) if isinstance(sequence, (int, float)) else None
        return annotate_regression_case(
            workspace_root,
            case_id, str(body.get("expected_mode") or ""), expected_seq,
            str(body.get("expected_span_id") or ""),
            annotator=str(body.get("annotator") or "http"),
            notes=str(body.get("notes") or ""))
    raise JudgeError(f"unknown judge action: {action}", code="judge_action_unknown")
