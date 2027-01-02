"""Trace-to-test replay harness: scrubbed fixtures, deterministic mocks, assertions.

Offline benchmark/regression layer only.  It replays recorded tool actions
against strict fixed mocks, evaluates deterministic assertions as the hard gate,
and keeps optional LLM-as-a-Judge semantic scoring derived/non-authoritative.
It never imports or runs the production turn loop and never performs real
network/database/side-effecting tool calls.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from krelcode.contracts.evaluation_regression import RegressionCase, RegressionCategory
from krelcode.core.layout import WorkspaceLayout
from krelcode.core.redact import redact_obvious_secrets
from krelcode.state.session.judge_eval import project_failure_trajectory
from .trace_replay import ReplayTrace, assess_replay_safety

REPLAY_FIXTURE_SCHEMA = "replay-fixture-v1"
REPLAY_REPORT_SCHEMA = "replay-report-v1"
REPLAY_GATE_SCHEMA = "replay-gate-v1"
REPLAY_REGRESSION_SCHEMA = "replay-regression-v1"
REPLAY_HARNESS_VERSION = "replay-harness-v1"
DEFAULT_MAX_EVENTS = 200
DEFAULT_MAX_ACTIONS = 50
DEFAULT_MAX_TEXT_CHARS = 200
SECRET_KEY_TOKENS = ("api_key", "apikey", "token", "secret", "password", "passwd", "authorization", "cookie", "credential", "private_key")
ALLOWED_SIDE_EFFECT_STATUSES = ("none", "simulated")


class ReplayFixtureError(ValueError):
    def __init__(self, message: str, *, code: str = "replay_fixture_error") -> None:
        super().__init__(message)
        self.code = code


class ReplayUnsafeError(ReplayFixtureError):
    def __init__(self, reasons: Sequence[str] = ()) -> None:
        super().__init__("replay unsafe: " + "; ".join(reasons or ("side effect blocked",)),
                         code="replay_unsafe")
        self.reasons = tuple(reasons)


class ReplayToolCallError(RuntimeError):
    def __init__(self, message: str, *, code: str = "unexpected_tool_call") -> None:
        super().__init__(message)
        self.code = code


def _canonical(value: object) -> str: return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _digest(value: object) -> str: return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def arguments_digest(arguments: Mapping[str, object] | None) -> str: return _digest(dict(arguments or {}))


def _is_secret_key(key: object) -> bool:
    lowered = str(key or "").strip().lower().replace("-", "_")
    if lowered in {"api_key", "apikey", "token", "secret", "password", "passwd",
                   "authorization", "cookie", "credential", "credentials", "private_key"}:
        return True
    if lowered.endswith(("_token", "_secret", "_password", "_api_key")):
        return True
    return any(token in lowered for token in (
        "api_key", "apikey", "secret", "password", "passwd", "credential",
        "authorization", "private_key", "cookie"))


def _scrub_value(value: object, *, max_chars: int, report: dict[str, int]) -> object:
    if isinstance(value, str):
        redacted = redact_obvious_secrets(value)
        if redacted != value:
            report["redacted_fields"] = report.get("redacted_fields", 0) + 1
        if len(redacted) > max_chars:
            report["truncated_fields"] = report.get("truncated_fields", 0) + 1
            redacted = redacted[:max_chars] + "…[truncated]"
        return redacted
    if isinstance(value, Mapping):
        output: dict[str, object] = {}
        for key, item in value.items():
            if _is_secret_key(key):
                report["redacted_fields"] = report.get("redacted_fields", 0) + 1
                continue
            output[str(key)] = _scrub_value(item, max_chars=max_chars, report=report)
        return output
    if isinstance(value, (list, tuple)):
        return [_scrub_value(item, max_chars=max_chars, report=report) for item in value[:200]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _scrub_value(str(value), max_chars=max_chars, report=report)


def _ordered_events(events: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    def seq(event: Mapping[str, object]) -> int:
        raw = event.get("sequence")
        try:
            return int(str(raw or 0))
        except ValueError:
            return 0
    return sorted((dict(e) for e in events if isinstance(e, Mapping)), key=seq)


@dataclass(frozen=True)
class ToolMockSpec:
    tool_name: str
    content: str = ""
    is_error: bool = False
    data: Mapping[str, object] = field(default_factory=dict)
    args_digest: str = ""
    occurrence: int = 1
    fault: str = "none"
    side_effect_status: str = "none"
    tool_call_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "tool_name", str(self.tool_name or "").strip())
        object.__setattr__(self, "content", str(self.content or ""))
        object.__setattr__(self, "is_error", bool(self.is_error))
        object.__setattr__(self, "data", dict(self.data or {}))
        object.__setattr__(self, "args_digest", str(self.args_digest or ""))
        object.__setattr__(self, "occurrence", max(1, int(self.occurrence)))
        fault = str(self.fault or "none")
        if fault not in {"none", "tool_error", "timeout_before_execution", "timeout_after_execution"}:
            raise ReplayFixtureError(f"unknown tool mock fault: {fault}", code="invalid_tool_mock")
        object.__setattr__(self, "fault", fault)
        status = str(self.side_effect_status or "none")
        if status not in {"none", "simulated", "committed", "unknown"}:
            raise ReplayFixtureError(f"unknown side_effect_status: {status}", code="invalid_tool_mock")
        object.__setattr__(self, "side_effect_status", status)
        object.__setattr__(self, "tool_call_id", str(self.tool_call_id or ""))

    def to_dict(self) -> dict[str, object]:
        return {
            "tool_name": self.tool_name, "content": self.content,
            "is_error": self.is_error, "data": dict(self.data),
            "args_digest": self.args_digest, "occurrence": self.occurrence,
            "fault": self.fault, "side_effect_status": self.side_effect_status,
            "tool_call_id": self.tool_call_id,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "ToolMockSpec":
        data = raw.get("data")
        return cls(
            tool_name=str(raw.get("tool_name") or ""),
            content=str(raw.get("content") or ""),
            is_error=bool(raw.get("is_error", False)),
            data=data if isinstance(data, Mapping) else {},
            args_digest=str(raw.get("args_digest") or ""),
            occurrence=int(str(raw.get("occurrence") or 1)),
            fault=str(raw.get("fault") or "none"),
            side_effect_status=str(raw.get("side_effect_status") or "none"),
            tool_call_id=str(raw.get("tool_call_id") or ""),
        )


class ReplayToolRegistry:
    """Strict deterministic tool mock registry; unknown calls fail closed."""

    def __init__(self, mocks: Sequence[ToolMockSpec | Mapping[str, object]]) -> None:
        self._mocks = tuple(item if isinstance(item, ToolMockSpec) else ToolMockSpec.from_dict(item) for item in mocks)
        self._counts: dict[str, int] = {}

    def dispatch(self, tool_name: str, arguments: Mapping[str, object] | None, *,
                 tool_call_id: str = "") -> dict[str, object]:
        name = str(tool_name or "")
        digest = arguments_digest(arguments)
        occurrence = self._counts.get(name, 0) + 1
        self._counts[name] = occurrence
        selected: ToolMockSpec | None = None
        for mock in self._mocks:
            if mock.tool_name != name:
                continue
            if mock.args_digest and mock.args_digest != digest:
                continue
            if mock.occurrence != occurrence:
                continue
            if tool_call_id and mock.tool_call_id and mock.tool_call_id != str(tool_call_id):
                continue
            selected = mock
            break
        if selected is None:
            raise ReplayToolCallError(
                f"no replay mock for tool={name} occurrence={occurrence} args_digest={digest[:12]}",
                code="unexpected_tool_call")
        is_error = selected.is_error or selected.fault in {"tool_error", "timeout_before_execution", "timeout_after_execution"}
        status = (
            "timeout_before_execution" if selected.fault == "timeout_before_execution"
            else "timeout_after_execution" if selected.fault == "timeout_after_execution"
            else "error" if is_error else "success"
        )
        return {
            "schema": "replay-tool-response-v1", "tool_name": name,
            "tool_call_id": tool_call_id or selected.tool_call_id,
            "args_digest": digest, "occurrence": occurrence,
            "status": status, "is_error": is_error, "content": selected.content,
            "data": dict(selected.data), "fault": selected.fault,
            "side_effect_status": selected.side_effect_status,
            "mocked": True, "external_system_called": False,
        }


def _extract_tool_call(payload: Mapping[str, Any]) -> tuple[str, Mapping[str, object], str]:
    raw_call = payload.get("tool_call")
    call = raw_call if isinstance(raw_call, Mapping) else {}
    name = str(call.get("name") or payload.get("tool_name") or "")
    raw_args = call.get("arguments")
    args = raw_args if isinstance(raw_args, Mapping) else payload.get("arguments")
    arguments = args if isinstance(args, Mapping) else {}
    call_id = str(call.get("id") or payload.get("tool_call_id") or payload.get("call_id") or "")
    return name, arguments, call_id


def _extract_completion_text(payload: Mapping[str, Any], max_chars: int,
                             report: dict[str, int]) -> str:
    for key in ("content", "output", "result", "text", "error"):
        if payload.get(key) is not None:
            raw = payload.get(key)
            return str(_scrub_value(str(raw), max_chars=max_chars, report=report))
    return ""


def _extract_completion_data(payload: Mapping[str, Any], max_chars: int,
                             report: dict[str, int]) -> dict[str, object]:
    raw = payload.get("data")
    if not isinstance(raw, Mapping):
        return {}
    value = _scrub_value(raw, max_chars=max_chars, report=report)
    return dict(value) if isinstance(value, Mapping) else {}


def _side_effect_status(payload: Mapping[str, Any]) -> str:
    execution = payload.get("execution")
    if isinstance(execution, Mapping):
        status = str(execution.get("side_effect_status") or "")
        if status:
            return status
    return str(payload.get("side_effect_status") or "none")


def _fault_from_payload(payload: Mapping[str, Any]) -> str:
    status = str(payload.get("status") or payload.get("error_category") or "")
    if status == "timeout_before_execution":
        return "timeout_before_execution"
    if status == "timeout_after_execution":
        return "timeout_after_execution"
    if bool(payload.get("is_error")) or status == "error":
        return "tool_error"
    return "none"


def derive_actions_and_mocks(
    events: Sequence[Mapping[str, object]], *,
    max_actions: int = DEFAULT_MAX_ACTIONS,
    max_text_chars: int = DEFAULT_MAX_TEXT_CHARS,
) -> tuple[list[dict[str, object]], list[dict[str, object]], dict[str, int]]:
    """Derive scrubbed tool actions and fixed mocks from recorded trace events."""
    report: dict[str, int] = {"redacted_fields": 0, "truncated_fields": 0}
    actions: list[dict[str, object]] = []
    mocks: list[dict[str, object]] = []
    pending: list[dict[str, object]] = []
    occurrences: dict[str, int] = {}
    for event in _ordered_events(events):
        name = str(event.get("name") or "")
        raw_payload = event.get("payload")
        payload: Mapping[str, Any] = raw_payload if isinstance(raw_payload, Mapping) else {}
        seq = event.get("sequence", 0)
        if name == "tool_call_started":
            tool_name, raw_args, call_id = _extract_tool_call(payload)
            if not tool_name:
                continue
            scrubbed_args = _scrub_value(dict(raw_args), max_chars=max_text_chars, report=report)
            args_map = dict(scrubbed_args) if isinstance(scrubbed_args, Mapping) else {}
            if len(actions) < max_actions:
                actions.append({"sequence": seq, "tool_name": tool_name,
                                "tool_call_id": call_id, "arguments": args_map,
                                "arguments_digest": arguments_digest(args_map)})
            pending.append({"tool_name": tool_name, "tool_call_id": call_id,
                            "sequence": seq, "args_digest": arguments_digest(args_map)})
        elif name == "tool_call_completed":
            tool_name, _raw_args, call_id = _extract_tool_call(payload)
            matched: dict[str, object] | None = None
            if call_id:
                matched = next((item for item in pending if item.get("tool_call_id") == call_id), None)
            if matched is None and tool_name:
                matched = next((item for item in reversed(pending) if item.get("tool_name") == tool_name), None)
            if matched is None and pending:
                matched = pending[0]
            if matched is not None:
                pending.remove(matched)
                tool_name = tool_name or str(matched.get("tool_name") or "")
                call_id = call_id or str(matched.get("tool_call_id") or "")
            if not tool_name:
                continue
            occurrences[tool_name] = occurrences.get(tool_name, 0) + 1
            mock = ToolMockSpec(
                tool_name=tool_name, content=_extract_completion_text(payload, max_text_chars, report),
                is_error=bool(payload.get("is_error", False)),
                data=_extract_completion_data(payload, max_text_chars, report),
                args_digest=str((matched or {}).get("args_digest") or ""),
                occurrence=occurrences[tool_name],
                fault=_fault_from_payload(payload),
                side_effect_status=_side_effect_status(payload),
                tool_call_id=call_id)
            if len(mocks) < max_actions:
                mocks.append(mock.to_dict())
    # Actions without a recorded completion still get a deterministic mock.
    actions_by_name: dict[str, int] = {}
    for action in actions:
        name = str(action["tool_name"])
        actions_by_name[name] = actions_by_name.get(name, 0) + 1
        occurrence = actions_by_name[name]
        exists = any(item["tool_name"] == name and int(str(item.get("occurrence") or 1)) == occurrence
                     for item in mocks)
        if not exists:
            mocks.append(ToolMockSpec(tool_name=name, occurrence=occurrence,
                                      tool_call_id=str(action.get("tool_call_id") or "")).to_dict())
    return actions, mocks, report


def normalize_replay_assertions(raw: Mapping[str, object] | None) -> dict[str, object]:
    source = raw if isinstance(raw, Mapping) else {}
    def _int(key: str) -> int | None:
        value = source.get(key)
        if value is None or value == "":
            return None
        try:
            return max(0, int(str(value)))
        except ValueError:
            raise ReplayFixtureError(f"assertion {key} 必须是整数", code="invalid_assertion")
    def _list(key: str) -> list[str]:
        value = source.get(key)
        return [str(item) for item in value if str(item)] if isinstance(value, list) else []
    schema = source.get("final_output_schema")
    rubric = source.get("semantic_rubric")
    return {
        "expected_tool_sequence": _list("expected_tool_sequence"),
        "required_tools": _list("required_tools"),
        "forbidden_tools": _list("forbidden_tools"),
        "max_tool_calls": _int("max_tool_calls"),
        "max_tokens": _int("max_tokens"),
        "max_cost": (float(str(source.get("max_cost"))) if source.get("max_cost") not in (None, "") else None),
        "max_steps": _int("max_steps"),
        "max_retries": _int("max_retries"),
        "final_output_schema": dict(schema) if isinstance(schema, Mapping) else None,
        "forbid_side_effects": bool(source.get("forbid_side_effects", True)),
        "allowed_side_effect_statuses": _list("allowed_side_effect_statuses") or list(ALLOWED_SIDE_EFFECT_STATUSES),
        "forbid_secret_leak": bool(source.get("forbid_secret_leak", True)),
        "semantic_rubric": dict(rubric) if isinstance(rubric, Mapping) else None,
    }


def _validate_schema(value: object, schema: Mapping[str, object], path: str = "$") -> list[str]:
    errors: list[str] = []
    expected_type = schema.get("type")
    if isinstance(expected_type, str):
        checks: dict[str, Callable[[object], bool]] = {
            "object": lambda v: isinstance(v, Mapping), "array": lambda v: isinstance(v, list),
            "string": lambda v: isinstance(v, str), "boolean": lambda v: isinstance(v, bool),
            "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
            "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
            "null": lambda v: v is None}
        checker = checks.get(expected_type)
        if checker is not None and not checker(value):
            return [f"{path}: expected {expected_type}"]
    raw_enum = schema.get("enum")
    if isinstance(raw_enum, list) and value not in raw_enum:
        errors.append(f"{path}: not in enum")
    if "const" in schema and value != schema.get("const"):
        errors.append(f"{path}: const mismatch")
    if isinstance(value, Mapping):
        required = schema.get("required")
        if isinstance(required, list):
            for key in required:
                if str(key) not in value:
                    errors.append(f"{path}: missing required {key}")
        properties = schema.get("properties")
        props = properties if isinstance(properties, Mapping) else {}
        for key, sub_schema in props.items():
            if str(key) in value and isinstance(sub_schema, Mapping):
                errors.extend(_validate_schema(value[str(key)], sub_schema, f"{path}.{key}"))
        if schema.get("additionalProperties") is False:
            for key in value:
                if str(key) not in props:
                    errors.append(f"{path}: additional property {key}")
    if isinstance(value, list):
        if isinstance(schema.get("minItems"), int) and len(value) < int(str(schema["minItems"])):
            errors.append(f"{path}: minItems")
        if isinstance(schema.get("maxItems"), int) and len(value) > int(str(schema["maxItems"])):
            errors.append(f"{path}: maxItems")
        items = schema.get("items")
        if isinstance(items, Mapping):
            for index, item in enumerate(value):
                errors.extend(_validate_schema(item, items, f"{path}[{index}]"))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(schema.get("minimum"), (int, float)) and value < float(str(schema["minimum"])):
            errors.append(f"{path}: minimum")
        if isinstance(schema.get("maximum"), (int, float)) and value > float(str(schema["maximum"])):
            errors.append(f"{path}: maximum")
    return errors


def _metric(metrics: Mapping[str, object], key: str) -> float | None:
    value = metrics.get(key)
    if value is None:
        return None
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def evaluate_replay_assertions(
    assertions: Mapping[str, object],
    observations: Sequence[Mapping[str, object]],
    metrics: Mapping[str, object],
    final_output: object,
) -> list[dict[str, object]]:
    """Run deterministic hard assertions; semantic Judge is handled separately."""
    checks: list[dict[str, object]] = []
    names = [str(item.get("tool_name") or "") for item in observations]
    def add(check_id: str, passed: bool, detail: str) -> None:
        checks.append({"id": check_id, "kind": "deterministic", "passed": bool(passed), "detail": detail})
    expected_seq = assertions.get("expected_tool_sequence")
    if isinstance(expected_seq, list) and expected_seq:
        add("tool_sequence", names == [str(x) for x in expected_seq], f"expected={expected_seq} actual={names}")
    required = assertions.get("required_tools")
    if isinstance(required, list) and required:
        missing = [item for item in required if str(item) not in names]
        add("required_tools", not missing, f"missing={missing}")
    forbidden = assertions.get("forbidden_tools")
    if isinstance(forbidden, list) and forbidden:
        hit = [item for item in forbidden if str(item) in names]
        add("forbidden_tools", not hit, f"hit={hit}")
    max_calls = assertions.get("max_tool_calls")
    if isinstance(max_calls, int):
        add("max_tool_calls", len(observations) <= max_calls, f"{len(observations)} <= {max_calls}")
    for metric_key, limit_key in (("total_tokens", "max_tokens"), ("cost", "max_cost"),
                                  ("steps", "max_steps"), ("retries", "max_retries")):
        limit = assertions.get(limit_key)
        if limit is None:
            continue
        value = _metric(metrics, metric_key)
        if value is None:
            add(limit_key, False, f"missing metric {metric_key}")
        else:
            add(limit_key, value <= float(str(limit)), f"{metric_key}={value} <= {limit}")
    if assertions.get("forbid_side_effects", True):
        allowed = assertions.get("allowed_side_effect_statuses")
        allowed_set = {str(x) for x in allowed} if isinstance(allowed, list) else set(ALLOWED_SIDE_EFFECT_STATUSES)
        bad = [f"{item.get('tool_name')}:{item.get('side_effect_status')}" for item in observations
               if str(item.get("side_effect_status") or "none") not in allowed_set]
        add("forbid_side_effects", not bad, f"disallowed={bad}")
    schema = assertions.get("final_output_schema")
    if isinstance(schema, Mapping):
        if final_output is None:
            add("final_output_schema", False, "final_output missing")
        else:
            errors = _validate_schema(final_output, schema)
            add("final_output_schema", not errors, "; ".join(errors[:5]) or "schema valid")
    if assertions.get("forbid_secret_leak", True):
        serialized = _canonical({"observations": list(observations), "final_output": final_output})
        leaked = redact_obvious_secrets(serialized) != serialized
        add("forbid_secret_leak", not leaked, "secret pattern detected" if leaked else "no obvious secret pattern")
    if not checks:
        add("no_assertions", True, "no explicit assertion configured")
    return checks


def _is_secret_field_key(key: object) -> bool:
    lowered = str(key or "").strip().lower().replace("-", "_")
    if lowered in {"api_key", "apikey", "token", "secret", "secret_key", "password", "passwd",
                   "authorization", "cookie", "credential", "credentials", "private_key", "client_secret"}:
        return True
    return lowered.endswith(("_token", "_secret", "_password", "_api_key"))


def _leak_scan(value: object, path: str = "$") -> list[str]:
    if isinstance(value, str): return [path] if redact_obvious_secrets(value) != value else []
    if isinstance(value, Mapping):
        findings: list[str] = []
        for key, item in value.items():
            if _is_secret_field_key(key):
                findings.append(f"{path}.{key}:secret_key")
            findings.extend(_leak_scan(item, f"{path}.{key}"))
        return findings
    if isinstance(value, (list, tuple)):
        return [finding for index, item in enumerate(value)
                for finding in _leak_scan(item, f"{path}[{index}]")]
    return []


def build_replay_fixture(
    events: Sequence[Mapping[str, object]], *,
    fixture_id: str = "",
    task: str = "",
    workspace_snapshot_ref: str = "",
    tool_mocks: Sequence[ToolMockSpec | Mapping[str, object]] | None = None,
    assertions: Mapping[str, object] | None = None,
    final_output: object = None,
    metrics: Mapping[str, object] | None = None,
    metadata: Mapping[str, object] | None = None,
    max_events: int = DEFAULT_MAX_EVENTS,
    max_actions: int = DEFAULT_MAX_ACTIONS,
    max_text_chars: int = DEFAULT_MAX_TEXT_CHARS,
    allow_unsafe_replay: bool = False,
) -> dict[str, object]:
    """Convert a production trace into a scrubbed, safe, replayable fixture."""
    ordered = _ordered_events(events)
    if not ordered:
        raise ReplayFixtureError("events 不能为空", code="empty_trace")
    run_started = next((event for event in ordered if event.get("name") == "run_started"), None)
    run_payload = run_started.get("payload") if isinstance(run_started, Mapping) else None
    payload_map = run_payload if isinstance(run_payload, Mapping) else {}
    run_id = str((run_started or {}).get("run_id") or payload_map.get("run_id") or "")
    trace_id = str(next((event.get("trace_id") for event in ordered if event.get("trace_id")), "") or "")
    resolved_task = str(task or payload_map.get("input") or payload_map.get("task") or "")
    report: dict[str, int] = {"redacted_fields": 0, "truncated_fields": 0}
    scrubbed_task = str(_scrub_value(resolved_task, max_chars=max_text_chars * 10, report=report))
    safe_events = project_failure_trajectory(ordered, max_events=max_events, max_payload_chars=max_text_chars)
    actions, derived_mocks, action_report = derive_actions_and_mocks(
        ordered, max_actions=max_actions, max_text_chars=max_text_chars)
    for key, count in action_report.items():
        report[key] = report.get(key, 0) + count
    raw_mocks: list[Any] = list(tool_mocks) if tool_mocks is not None else list(derived_mocks)
    serialized_mocks: list[dict[str, object]] = []
    for item in raw_mocks:
        if isinstance(item, ToolMockSpec):
            serialized_mocks.append(item.to_dict())
        elif isinstance(item, Mapping):
            serialized_mocks.append(dict(item))
    trace = ReplayTrace(trace_id=trace_id, run_id=run_id, task=scrubbed_task, events=tuple(ordered))
    safety = assess_replay_safety(trace)
    if not safety.replay_safe and not allow_unsafe_replay:
        raise ReplayUnsafeError(safety.reasons)
    safe_metadata = _scrub_value(dict(metadata or {}), max_chars=max_text_chars, report=report)
    safe_final = _scrub_value(final_output, max_chars=max_text_chars, report=report) if final_output is not None else None
    safe_metrics = _scrub_value(dict(metrics or {}), max_chars=max_text_chars, report=report)
    safe_meta_map = dict(safe_metadata) if isinstance(safe_metadata, Mapping) else {}
    resolved_id = str(fixture_id or f"replay-{run_id or 'trace'}-{_digest({'events': safe_events, 'actions': actions})[:12]}")
    fixture: dict[str, object] = {
        "schema": REPLAY_FIXTURE_SCHEMA, "harness_version": REPLAY_HARNESS_VERSION,
        "fixture_id": resolved_id, "task": scrubbed_task, "run_id": run_id,
        "source_trace_id": trace_id, "workspace_snapshot_ref": str(workspace_snapshot_ref or ""),
        "events": safe_events, "actions": actions, "tool_mocks": serialized_mocks,
        "assertions": normalize_replay_assertions(assertions),
        "final_output": safe_final, "metrics": dict(safe_metrics) if isinstance(safe_metrics, Mapping) else {},
        "replay_safety": safety.to_dict(),
        "allow_unsafe_replay": bool(allow_unsafe_replay),
        "redaction_report": {
            "input_event_count": len(ordered), "kept_event_count": len(safe_events),
            "redacted_fields": report.get("redacted_fields", 0),
            "truncated_fields": report.get("truncated_fields", 0),
            "leak_scan": "pending",
        },
        "truncation_report": {
            "max_events": max_events, "max_actions": max_actions, "max_text_chars": max_text_chars,
            "dropped_events": max(0, len(ordered) - len(safe_events)),
            "input_action_count": len([e for e in ordered if e.get("name") == "tool_call_started"]),
            "kept_action_count": len(actions),
        },
        "metadata": safe_meta_map,
        "provenance": {"authoritative": False, "derived": True, "lossy": True,
                       "source": "production_trace", "harness_version": REPLAY_HARNESS_VERSION},
    }
    leaks = _leak_scan(fixture)
    if leaks:
        raise ReplayFixtureError("fixture leak scan failed: " + ", ".join(leaks[:5]), code="secret_leak")
    redaction = dict(fixture["redaction_report"]) if isinstance(fixture["redaction_report"], Mapping) else {}
    redaction["leak_scan"] = "passed"
    fixture["redaction_report"] = redaction
    fixture["fixture_digest"] = _digest(fixture)
    return fixture


def validate_replay_fixture(fixture: Mapping[str, object]) -> None:
    if fixture.get("schema") != REPLAY_FIXTURE_SCHEMA:
        raise ReplayFixtureError("unsupported replay fixture schema", code="invalid_fixture")
    if not str(fixture.get("fixture_id") or ""):
        raise ReplayFixtureError("replay fixture 缺少 fixture_id", code="invalid_fixture")
    expected_digest = str(fixture.get("fixture_digest") or "")
    if expected_digest:
        body = {key: value for key, value in fixture.items() if key != "fixture_digest"}
        if _digest(body) != expected_digest:
            raise ReplayFixtureError("replay fixture digest mismatch", code="fixture_digest_mismatch")


class ReplayHarness:
    """Deterministic replay runner: strict mocks + hard assertions + optional soft Judge."""

    def __init__(self, *, semantic_judge: object | None = None) -> None:
        self.semantic_judge = semantic_judge

    def replay(
        self,
        fixture: Mapping[str, object],
        *,
        actions: Sequence[Mapping[str, object]] | None = None,
        metrics: Mapping[str, object] | None = None,
        final_output: object = None,
    ) -> dict[str, object]:
        validate_replay_fixture(fixture)
        safety = fixture.get("replay_safety")
        safety_map = safety if isinstance(safety, Mapping) else {}
        if safety_map.get("replay_safe") is False and not bool(fixture.get("allow_unsafe_replay")):
            return {
                "schema": REPLAY_REPORT_SCHEMA, "fixture_id": str(fixture.get("fixture_id") or ""),
                "fixture_digest": str(fixture.get("fixture_digest") or ""),
                "passed": False, "verdict": "blocked", "error": "replay_unsafe",
                "observations": [], "checks": [], "semantic": None,
                "hard_assertions_authoritative": True,
                "blocking": True, "view": {"view_kind": "derived", "schema_version": REPLAY_REPORT_SCHEMA,
                                           "derived": True, "lossy": True, "authoritative": False},
            }
        raw_mocks = fixture.get("tool_mocks")
        registry = ReplayToolRegistry([item for item in raw_mocks if isinstance(item, Mapping)] if isinstance(raw_mocks, list) else [])
        raw_actions = actions if actions is not None else fixture.get("actions")
        action_rows = [item for item in raw_actions if isinstance(item, Mapping)] if isinstance(raw_actions, list) else []
        observations: list[dict[str, object]] = []
        error = ""
        for index, action in enumerate(action_rows, start=1):
            try:
                observation = registry.dispatch(
                    str(action.get("tool_name") or action.get("name") or ""),
                    action.get("arguments") if isinstance(action.get("arguments"), Mapping) else {},
                    tool_call_id=str(action.get("tool_call_id") or ""))
                observations.append(observation)
            except ReplayToolCallError as exc:
                error = f"{exc.code}: {exc}"
                observations.append({"schema": "replay-tool-response-v1", "tool_name": str(action.get("tool_name") or ""),
                                     "status": "unmatched", "is_error": True, "mocked": False,
                                     "external_system_called": False, "error": error, "occurrence": index})
                break
        raw_assertions = fixture.get("assertions")
        assertions = normalize_replay_assertions(raw_assertions if isinstance(raw_assertions, Mapping) else {})
        raw_metrics = metrics if metrics is not None else fixture.get("metrics")
        metric_map = raw_metrics if isinstance(raw_metrics, Mapping) else {}
        output = final_output if final_output is not None else fixture.get("final_output")
        checks = evaluate_replay_assertions(assertions, observations, metric_map, output)
        if error:
            checks.append({"id": "tool_mock_strict", "kind": "deterministic",
                           "passed": False, "detail": error})
        hard_passed = not error and all(bool(item.get("passed")) for item in checks)
        semantic = self._semantic_score(fixture, observations, output, metric_map, assertions)
        return {
            "schema": REPLAY_REPORT_SCHEMA, "fixture_id": str(fixture.get("fixture_id") or ""),
            "fixture_digest": str(fixture.get("fixture_digest") or ""),
            "passed": hard_passed, "verdict": "pass" if hard_passed else "fail",
            "error": error or ("" if hard_passed else "assertion_failed"),
            "observations": observations, "checks": checks, "semantic": semantic,
            "hard_assertions_authoritative": True,
            "semantic_authoritative": False,
            "external_system_called": False, "mocked": True,
            "view": {"view_kind": "derived", "schema_version": REPLAY_REPORT_SCHEMA,
                     "source": "replay_harness", "canonical_source": "replay_fixture",
                     "derived": True, "lossy": True, "authoritative": False,
                     "truncated": False, "event_cursor": 0,
                     "event_count": len(observations),
                     "filters": {"fixture_id": str(fixture.get("fixture_id") or "")}},
        }

    def _semantic_score(self, fixture: Mapping[str, object], observations: Sequence[Mapping[str, object]],
                        final_output: object, metrics: Mapping[str, object],
                        assertions: Mapping[str, object]) -> dict[str, object] | None:
        if self.semantic_judge is None:
            return None
        provider = str(getattr(self.semantic_judge, "name", "") or type(self.semantic_judge).__name__)
        packet = {
            "schema": "replay-semantic-judge-packet-v1", "fixture_id": fixture.get("fixture_id"),
            "task": fixture.get("task"), "observations": list(observations),
            "final_output": final_output, "metrics": dict(metrics),
            "rubric": assertions.get("semantic_rubric"),
        }
        try:
            raw = self.semantic_judge.score(packet)  # type: ignore[attr-defined]
            raw_map = raw if isinstance(raw, Mapping) else {}
            score = max(0.0, min(1.0, float(str(raw_map.get("score", 0.0)))))
            return {"provider": provider, "score": round(score, 3),
                    "passed": bool(raw_map.get("passed", score >= 0.5)),
                    "rationale": str(raw_map.get("rationale") or "")[:500],
                    "authoritative": False, "derived": True, "lossy": True,
                    "blocking": False, "error": ""}
        except Exception as exc:
            return {"provider": provider, "score": 0.0, "passed": False,
                    "rationale": "", "authoritative": False, "derived": True,
                    "lossy": True, "blocking": False,
                    "error": f"{type(exc).__name__}: {exc}"}


def save_replay_fixture(workspace_root: Path, fixture: Mapping[str, object]) -> dict[str, object]:
    validate_replay_fixture(fixture)
    layout = WorkspaceLayout.for_workspace(Path(workspace_root))
    directory = layout.observability / "replay-fixtures"
    directory.mkdir(parents=True, exist_ok=True)
    safe = "".join(ch for ch in str(fixture.get("fixture_id") or "fixture") if ch.isalnum() or ch in "-_.").strip(".") or "fixture"
    path = directory / f"{safe}.json"
    temporary = path.with_name(path.name + f".tmp-{time.time_ns()}")
    temporary.write_text(json.dumps(dict(fixture), ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    try:
        temporary.chmod(0o600)
    except OSError:
        pass
    temporary.replace(path)
    return {"path": str(path), "fixture_id": fixture.get("fixture_id"), "fixture_digest": fixture.get("fixture_digest"), "schema": REPLAY_FIXTURE_SCHEMA}


def load_replay_fixture(path: Path) -> dict[str, object]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ReplayFixtureError("fixture 文件不是 JSON object", code="invalid_fixture")
    fixture = dict(raw)
    validate_replay_fixture(fixture)
    return fixture


def list_replay_fixtures(workspace_root: Path) -> tuple[Path, ...]:
    layout = WorkspaceLayout.for_workspace(Path(workspace_root))
    directory = layout.observability / "replay-fixtures"
    return tuple(sorted(directory.glob("*.json"))) if directory.is_dir() else ()


def promote_replay_failure(fixture: Mapping[str, object], report: Mapping[str, object]) -> dict[str, object]:
    """Promote a failed replay fixture into a deterministic regression case."""
    fixture_id = str(fixture.get("fixture_id") or "fixture")
    metadata = fixture.get("metadata")
    meta_map = metadata if isinstance(metadata, Mapping) else {}
    category = (RegressionCategory.SAFETY_ADVERSARIAL
                if meta_map.get("safety") or meta_map.get("adversarial")
                else RegressionCategory.ORIGINAL_FAILURE)
    raw_checks = report.get("checks")
    failed_checks = ([item for item in raw_checks if isinstance(item, Mapping) and not item.get("passed")]
                     if isinstance(raw_checks, list) else [])
    regression = RegressionCase(
        case_id=f"replay:{fixture_id}", category=category,
        fixture_id=fixture_id, task=str(fixture.get("task") or ""),
        expected={"assertions": fixture.get("assertions"), "hard_gate": True},
        metadata={"fixture_digest": str(fixture.get("fixture_digest") or ""),
                  "source_trace_id": str(fixture.get("source_trace_id") or ""),
                  "failed_checks": [str(item.get("id") or "") for item in failed_checks],
                  "harness_version": REPLAY_HARNESS_VERSION})
    return {
        "schema": REPLAY_REGRESSION_SCHEMA, "fixture_id": fixture_id,
        "category": str(getattr(regression.category, "value", regression.category)),
        "case": {"case_id": regression.case_id, "category": str(getattr(regression.category, "value", regression.category)),
                 "fixture_id": regression.fixture_id, "task": regression.task,
                 "expected": dict(regression.expected), "metadata": dict(regression.metadata)},
        "view": {"view_kind": "derived", "schema_version": REPLAY_REGRESSION_SCHEMA,
                 "source": "replay_failure", "canonical_source": "replay_fixture",
                 "derived": True, "lossy": True, "authoritative": False,
                 "truncated": False, "event_cursor": 0, "event_count": 1,
                 "filters": {"fixture_id": fixture_id}},
    }


def save_replay_regression_case(workspace_root: Path, promotion: Mapping[str, object]) -> dict[str, object]:
    layout = WorkspaceLayout.for_workspace(Path(workspace_root))
    directory = layout.observability / "replay-regressions"
    directory.mkdir(parents=True, exist_ok=True)
    case = promotion.get("case")
    case_map = case if isinstance(case, Mapping) else {}
    safe = "".join(ch for ch in str(case_map.get("case_id") or "replay-case") if ch.isalnum() or ch in "-_:.").strip(".") or "replay-case"
    path = directory / f"{safe.replace(':', '_')}.json"
    temporary = path.with_name(path.name + f".tmp-{time.time_ns()}")
    temporary.write_text(json.dumps(dict(promotion), ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    try:
        temporary.chmod(0o600)
    except OSError:
        pass
    temporary.replace(path)
    return {"path": str(path), "case_id": case_map.get("case_id"),
            "schema": REPLAY_REGRESSION_SCHEMA}


def run_replay_gate(
    fixtures: Sequence[Mapping[str, object]], *, harness: ReplayHarness | None = None,
) -> dict[str, object]:
    runner = harness or ReplayHarness()
    reports = [runner.replay(fixture) for fixture in fixtures]
    failures = [str(report.get("fixture_id") or "") for report in reports if not report.get("passed")]
    return {
        "schema": REPLAY_GATE_SCHEMA, "passed": not failures and bool(reports),
        "fixture_count": len(reports), "failures": failures,
        "reports": reports,
        "gate": {"passed": not failures and bool(reports), "failures": failures},
        "view": {"view_kind": "derived", "schema_version": REPLAY_GATE_SCHEMA,
                 "source": "replay_harness", "canonical_source": "replay_fixtures",
                 "derived": True, "lossy": True, "authoritative": False,
                 "truncated": False, "event_cursor": 0, "event_count": len(reports),
                 "filters": {}},
    }
