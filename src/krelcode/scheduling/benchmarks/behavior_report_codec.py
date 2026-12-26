"""Decoding of persisted behavior-report payloads."""

from __future__ import annotations

from typing import Mapping, Sequence
from krelcode.contracts.rollout import RolloutFailureInfo, RolloutEnvironmentInfo, RolloutTimings, valid_failure_attribution

from .behavior_models import (
    register_report_decoder,
    BEHAVIOR_BENCHMARK_SCHEMA_VERSION,
    BehaviorCheck,
    BehaviorMetric,
    BehaviorReport,
    BehaviorTrialResult,
    ToolObservation,
    WorkspaceDiff,
    _attribution_for_status,
    _infer_trial_status,
)


def _behavior_report_from_mapping(payload: Mapping[str, object]) -> BehaviorReport:
    """Strictly restore a saved content-light report.

    Saved shards are enough to reconstruct every aggregate metric because the
    content-light contract retains checks, tool outcomes and trial durations.
    Free-form answers and tool arguments are rejected rather than ignored.
    """
    if payload.get("kind") != "live_model_behavior":
        raise ValueError("不是 live_model_behavior 报告")
    if _report_int(
        payload.get("schema_version"), "schema_version"
    ) != BEHAVIOR_BENCHMARK_SCHEMA_VERSION:
        raise ValueError("live benchmark report schema 不兼容")
    profile = dict(_report_mapping(payload.get("profile", {}), "profile"))
    results: list[BehaviorTrialResult] = []
    for index, raw_result in enumerate(
        _report_sequence(payload.get("results"), "results")
    ):
        item = _report_mapping(raw_result, f"results[{index}]")
        if "answer" in item:
            raise ValueError("分片聚合只接受 content-light report（禁止 answer）")
        checks: list[BehaviorCheck] = []
        for raw_check in _report_sequence(item.get("checks"), "checks"):
            check = _report_mapping(raw_check, "check")
            try:
                metric = BehaviorMetric(str(check.get("metric", "")))
            except ValueError as exc:
                raise ValueError(
                    f"未知 benchmark metric: {check.get('metric')}") from exc
            checks.append(BehaviorCheck(
                metric=metric,
                passed=bool(check.get("passed", False)),
                detail=str(check.get("detail", "") or ""),
            ))
        tools: list[ToolObservation] = []
        for raw_tool in _report_sequence(item.get("tools"), "tools"):
            tool = _report_mapping(raw_tool, "tool")
            if "arguments" in tool:
                raise ValueError(
                    "分片聚合只接受 content-light report（禁止工具 arguments）")
            arguments: dict[str, object] = {}
            if tool.get("path") is not None:
                arguments["path"] = str(tool["path"])
            data: dict[str, object] = {}
            if tool.get("exit_code") is not None:
                data["exit_code"] = tool["exit_code"]
            tools.append(ToolObservation(
                call_id=str(tool.get("call_id", "") or ""),
                name=str(tool.get("name", "") or ""),
                arguments=arguments,
                completed=bool(tool.get("completed", False)),
                is_error=bool(tool.get("is_error", False)),
                data=data,
                duration_ms=max(0, _report_int(
                    tool.get("duration_ms"), "tool.duration_ms")),
            ))
        diff = _report_mapping(
            item.get("workspace_diff", {}), "workspace_diff")
        usage_raw = _report_mapping(item.get("usage", {}), "usage")
        facts = dict(_report_mapping(item.get("facts", {}), "facts"))
        cost = item.get("cost_usd")
        error_kind = str(item.get("error_kind", "") or "")
        passed = bool(item.get("passed", False))
        raw_status = str(item.get("status", "") or "")
        status = _infer_trial_status(
            raw_status,
            passed=passed,
            error_kind=error_kind,
        )
        attribution = valid_failure_attribution(
            item.get("failure_attribution")
            or _attribution_for_status(status).value
        )
        raw_environment = item.get("environment")
        results.append(BehaviorTrialResult(
            case_id=str(item.get("case_id", "") or ""),
            trial=max(1, _report_int(item.get("trial"), "trial")),
            passed=passed,
            checks=tuple(checks),
            tools=tuple(tools),
            usage={
                str(key): _report_int(value, f"usage.{key}")
                for key, value in usage_raw.items()
            },
            cost_usd=(
                None if cost is None else _report_float(cost, "cost_usd")),
            duration_ms=max(0, _report_int(
                item.get("duration_ms"), "duration_ms")),
            error=str(item.get("error", "") or ""),
            error_kind=error_kind,
            workspace_diff=WorkspaceDiff(
                created=tuple(str(value) for value in _report_sequence(
                    diff.get("created"), "workspace_diff.created")),
                modified=tuple(str(value) for value in _report_sequence(
                    diff.get("modified"), "workspace_diff.modified")),
                deleted=tuple(str(value) for value in _report_sequence(
                    diff.get("deleted"), "workspace_diff.deleted")),
            ),
            facts=facts,
            status=status,
            failure_attribution=attribution,
            rollout_id=str(item.get("rollout_id", "") or ""),
            trace_id=str(item.get("trace_id", "") or ""),
            environment=(
                RolloutEnvironmentInfo.from_mapping(raw_environment)
                if isinstance(raw_environment, Mapping) else None
            ),
            timings=RolloutTimings.from_mapping(
                _report_mapping(item.get("timings", {}), "timings")),
            evaluation_integrity=_report_mapping(
                item.get("evaluation_integrity", {}),
                "evaluation_integrity",
            ),
            evidence_completeness=_report_mapping(
                item.get("evidence_completeness", {}),
                "evidence_completeness",
            ),
            evaluation_signals=_report_mapping(
                item.get("evaluation_signals", {}),
                "evaluation_signals",
            ),
            model_execution=_report_mapping(
                item.get("model_execution", {}),
                "model_execution",
            ),
            evaluation_evidence=_report_mapping(
                item.get("evaluation_evidence", {}),
                "evaluation_evidence",
            ),
            failure_info=(
                RolloutFailureInfo(**dict(raw_failure))
                if isinstance(
                    (raw_failure := item.get("failure_info")), Mapping)
                else None
            ),
        ))
    if any(not result.case_id for result in results):
        raise ValueError("benchmark result 缺少 case_id")
    if len({(item.case_id, item.trial) for item in results}) != len(results):
        raise ValueError("benchmark report 包含重复 case/trial")
    return BehaviorReport(
        schema_version=BEHAVIOR_BENCHMARK_SCHEMA_VERSION,
        generated_at=str(payload.get("generated_at", "") or ""),
        provider=str(payload.get("provider", "") or ""),
        model=str(payload.get("model", "") or ""),
        passed=bool(payload.get("passed", False)),
        results=tuple(results),
        duration_ms=max(0, _report_int(
            payload.get("duration_ms"), "duration_ms")),
        profile=profile,
    )


def _report_mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} 必须是 object")
    return value


def _report_int(value: object, label: str) -> int:
    if not isinstance(value, (int, float, str)):
        raise ValueError(f"{label} 必须是整数")
    try:
        return int(value or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 必须是整数") from exc


def _report_float(value: object, label: str) -> float:
    if not isinstance(value, (int, float, str)):
        raise ValueError(f"{label} 必须是数字")
    try:
        return float(value or 0.0)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 必须是数字") from exc


def _report_sequence(value: object, label: str) -> Sequence[object]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{label} 必须是数组")
    return value


register_report_decoder(_behavior_report_from_mapping)
