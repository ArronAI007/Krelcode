"""Validated, frozen-at-run-start ablation knobs.

Experiment profiles are intentionally not a generic mutation API.  Only named
safe knobs can be changed, and security ceilings (sandbox, approval, network,
credentials) are absent from the registry.  The Web UI writes the profile file;
the next Agent process validates and freezes it before composition.
"""
from __future__ import annotations

from ..core.layout import WorkspaceLayout
import argparse
import copy
import hashlib
import json
import math
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, MutableMapping, Sequence

from .journal import atomic_write_json
from .models import stable_hash, utc_timestamp


class ExperimentError(ValueError):
    """Invalid profile or unsafe/unknown experiment knob."""


@dataclass(frozen=True)
class ExperimentKnob:
    id: str
    label: str
    group: str
    kind: str
    description: str
    default: object
    options: tuple[str, ...] = ()
    risk: str = "low"
    restart_required: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "label": self.label,
            "group": self.group,
            "kind": self.kind,
            "description": self.description,
            "default": self.default,
            "options": list(self.options),
            "risk": self.risk,
            "restart_required": self.restart_required,
        }


KNOBS: tuple[ExperimentKnob, ...] = (
    ExperimentKnob(
        "context.enabled",
        "Context 装配",
        "Context",
        "boolean",
        "启用分层规则、工作上下文和 Context v3 装配。",
        True,
    ),
    ExperimentKnob(
        "context.compression",
        "自动 Compact",
        "Context",
        "boolean",
        "启用上下文微压缩与结构化摘要。",
        True,
    ),
    ExperimentKnob(
        "context.directory_rules",
        "目录级规则",
        "Context",
        "boolean",
        "允许按目录加载 AGENTS / KRELCODE 规则。",
        True,
    ),
    ExperimentKnob(
        "memory.mode",
        "Auto Memory",
        "Memory",
        "select",
        "控制稳定项目知识的候选、建议和自动写入行为。",
        "suggest",
        options=("off", "suggest", "auto"),
    ),
    ExperimentKnob(
        "prompt.authoring",
        "Prompt Authoring",
        "Prompt",
        "boolean",
        "启用可选 Prompt 编写契约与 Prompt Lab 工具。",
        False,
        risk="medium",
    ),
    ExperimentKnob(
        "mcp.enabled",
        "MCP",
        "Tools",
        "boolean",
        "启动并暴露配置的 MCP 工具与 Prompt。",
        True,
    ),
    ExperimentKnob(
        "tools.disabled",
        "禁用工具",
        "Tools",
        "multi_select",
        "从动态工具池中移除指定工具。",
        (),
        options=(
            "run_command", "write_file", "edit_file", "grep", "glob",
            "repo_map", "web_search", "web_fetch", "browser",
        ),
    ),
    ExperimentKnob(
        "features.enabled",
        "Feature Flags",
        "Runtime",
        "multi_select",
        "启用运行时功能开关；未知名称会被保留给扩展。",
        (),
        options=(),
    ),
)

KNOB_BY_ID = MappingProxyType({knob.id: knob for knob in KNOBS})


@dataclass(frozen=True)
class ExperimentProfile:
    id: str
    name: str
    description: str
    knobs: Mapping[str, object] = field(default_factory=dict)
    schema_version: int = 1
    updated_at: float = field(default_factory=utc_timestamp)

    def __post_init__(self) -> None:
        object.__setattr__(self, "knobs", MappingProxyType(dict(self.knobs)))

    @property
    def profile_hash(self) -> str:
        return stable_hash({
            "schema_version": self.schema_version,
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "knobs": dict(self.knobs),
        })

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "knobs": dict(self.knobs),
            "updated_at": self.updated_at,
            "profile_hash": self.profile_hash,
        }


@dataclass(frozen=True)
class AppliedExperiment:
    profile: ExperimentProfile
    warnings: tuple[str, ...] = ()

    @property
    def profile_hash(self) -> str:
        return self.profile.profile_hash


def _safe_profile_id(value: object) -> str:
    text = str(value or "").strip()
    filtered = "".join(
        char for char in text if char.isalnum() or char in {"-", "_"})
    return filtered[:80] or f"profile-{uuid.uuid4().hex[:12]}"


def _string_list(value: object, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    values = (value,) if isinstance(value, str) else value
    if not isinstance(values, (list, tuple)):
        raise ExperimentError(f"{field_name} 必须是字符串或字符串数组")
    output: list[str] = []
    for item in values:
        if not isinstance(item, str) or not item.strip():
            raise ExperimentError(f"{field_name} 只能包含非空字符串")
        normalized = item.strip()
        if normalized not in output:
            output.append(normalized)
    return tuple(output)


def validate_knobs(raw: Mapping[str, object]) -> dict[str, object]:
    normalized: dict[str, object] = {}
    for key, value in raw.items():
        knob_id = str(key).strip()
        knob = KNOB_BY_ID.get(knob_id)
        if knob is None:
            raise ExperimentError(f"不允许的实验开关: {knob_id}")
        if knob.kind == "boolean":
            if not isinstance(value, bool):
                raise ExperimentError(f"{knob_id} 必须是布尔值")
            normalized[knob_id] = value
        elif knob.kind == "select":
            selected = str(value or "").strip()
            if selected not in knob.options:
                raise ExperimentError(
                    f"{knob_id} 必须是 {', '.join(knob.options)} 之一")
            normalized[knob_id] = selected
        elif knob.kind == "multi_select":
            normalized[knob_id] = list(
                _string_list(value, knob_id))
        else:
            raise ExperimentError(f"未知开关类型: {knob.kind}")
    return normalized


def profile_from_mapping(raw: Mapping[str, object]) -> ExperimentProfile:
    raw_version = raw.get("schema_version") or 1
    if isinstance(raw_version, bool) or not isinstance(raw_version, (int, str)):
        raise ExperimentError("schema_version 必须是整数")
    try:
        version = int(raw_version)
    except ValueError as exc:
        raise ExperimentError("schema_version 必须是整数") from exc
    if version != 1:
        raise ExperimentError(f"不支持的实验 profile 版本: {version}")
    knobs_raw = raw.get("knobs") or {}
    if not isinstance(knobs_raw, Mapping):
        raise ExperimentError("knobs 必须是 object")
    profile_id = _safe_profile_id(raw.get("id"))
    name = str(raw.get("name") or "Untitled experiment").strip()[:120]
    description = str(raw.get("description") or "").strip()[:1_000]
    updated = raw.get("updated_at")
    updated_at = float(updated) if isinstance(updated, (int, float)) else utc_timestamp()
    return ExperimentProfile(
        id=profile_id,
        name=name,
        description=description,
        knobs=validate_knobs({
            str(key): value for key, value in knobs_raw.items()}),
        updated_at=updated_at,
    )


def load_profile(path: Path) -> ExperimentProfile:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ExperimentError(f"实验 profile 不存在: {path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise ExperimentError(f"实验 profile 读取失败: {path}: {exc}") from exc
    if not isinstance(raw, Mapping):
        raise ExperimentError("实验 profile 顶层必须是 object")
    return profile_from_mapping({str(key): value for key, value in raw.items()})


def save_profile(path: Path, profile: ExperimentProfile) -> None:
    atomic_write_json(Path(path), profile.to_dict())


def profile_warnings(profile: ExperimentProfile) -> tuple[str, ...]:
    warnings: list[str] = []
    if profile.knobs.get("context.enabled") is False and (
        profile.knobs.get("context.compression") is True
        or profile.knobs.get("context.directory_rules") is True
    ):
        warnings.append("Context 已关闭；compression/directory_rules 在本轮不会生效。")
    if profile.knobs.get("memory.mode") == "auto":
        warnings.append("Auto Memory 为 auto；建议同时记录 Memory 事件用于审计。")
    return tuple(warnings)


def _set_config(config: MutableMapping[str, Any], key: str, value: object) -> None:
    config[key] = copy.deepcopy(value)


def apply_profile(
    profile: ExperimentProfile,
    args: argparse.Namespace,
    config: MutableMapping[str, Any],
) -> AppliedExperiment:
    """Apply validated values to one build-local args/config copy."""

    knobs = profile.knobs
    if "context.enabled" in knobs:
        args.no_context = not bool(knobs["context.enabled"])
    if "context.compression" in knobs:
        args.no_compress = not bool(knobs["context.compression"])
    if "context.directory_rules" in knobs:
        section = config.get("context")
        context_section = dict(section) if isinstance(section, Mapping) else {}
        context_section["include_directory_rules"] = bool(
            knobs["context.directory_rules"])
        _set_config(config, "context", context_section)
    if "memory.mode" in knobs:
        args.memory_mode = str(knobs["memory.mode"])
    if "prompt.authoring" in knobs:
        section = config.get("prompt")
        prompt_section = dict(section) if isinstance(section, Mapping) else {}
        prompt_section["authoring"] = {"enabled": bool(
            knobs["prompt.authoring"])}
        _set_config(config, "prompt", prompt_section)
    if "mcp.enabled" in knobs:
        args.no_mcp = not bool(knobs["mcp.enabled"])
    if "tools.disabled" in knobs:
        section = config.get("tools")
        tools_section = dict(section) if isinstance(section, Mapping) else {}
        tools_section["disabled"] = list(
            _string_list(knobs["tools.disabled"], "tools.disabled"))
        _set_config(config, "tools", tools_section)
    if "features.enabled" in knobs:
        section = config.get("features")
        feature_section = dict(section) if isinstance(section, Mapping) else {}
        feature_section["enabled"] = list(
            _string_list(knobs["features.enabled"], "features.enabled"))
        _set_config(config, "features", feature_section)
    return AppliedExperiment(profile=profile, warnings=profile_warnings(profile))


def configured_profile_path(
    workspace: Path,
    config: Mapping[str, object],
) -> Path | None:
    section = config.get("observability")
    raw: object = None
    if isinstance(section, Mapping):
        raw = section.get("experiment_profile")
    if raw is False or raw == "":
        return None
    if raw is None:
        default = WorkspaceLayout.for_workspace(Path(workspace)).active_experiment
        return default if default.is_file() else None
    path = Path(str(raw)).expanduser()
    return path if path.is_absolute() else Path(workspace) / path


def load_and_apply_profile(
    args: argparse.Namespace,
    config: MutableMapping[str, Any],
    *,
    workspace: Path,
) -> AppliedExperiment | None:
    explicit = getattr(args, "experiment_profile", None)
    selected_path: Path | None
    if explicit:
        selected_path = Path(str(explicit)).expanduser()
    else:
        selected_path = configured_profile_path(workspace, config)
        if selected_path is None or not selected_path.is_file():
            return None
    profile = load_profile(selected_path)
    return apply_profile(profile, args, config)


def default_profile_path(workspace: Path) -> Path:
    return WorkspaceLayout.for_workspace(Path(workspace)).active_experiment


def empty_profile() -> ExperimentProfile:
    return ExperimentProfile(
        id=f"profile-{uuid.uuid4().hex[:12]}",
        name="Baseline",
        description="All experimental capabilities use their configured baseline.",
        knobs={knob.id: knob.default for knob in KNOBS},
        updated_at=utc_timestamp(),
    )


__all__ = [
    "AppliedExperiment",
    "ExperimentError",
    "ExperimentKnob",
    "ExperimentProfile",
    "KNOBS",
    "KNOB_BY_ID",
    "apply_profile",
    "configured_profile_path",
    "default_profile_path",
    "empty_profile",
    "load_and_apply_profile",
    "load_profile",
    "profile_from_mapping",
    "profile_warnings",
    "save_profile",
    "validate_knobs",
]


# -- Detailed span-level analyses (LLM / TOOL / RETRIEVAL) ----------------------------
def _span_check(
    verdict: str, coverage: str, evidence: Sequence[str], detail: str = "",
    **metrics: object,
) -> dict[str, object]:
    return {
        "verdict": verdict, "coverage": coverage,
        "evidence": list(evidence)[:20], "detail": detail[:300],
        **{key: value for key, value in metrics.items() if value is not None},
    }
def _span_overall(checks: Mapping[str, Mapping[str, object]]) -> tuple[str, str]:
    verdicts = [str(item.get("verdict") or "unknown") for item in checks.values()]
    coverages = {str(item.get("coverage") or "missing") for item in checks.values()}
    coverage = "missing" if coverages == {"missing"} else "full" if coverages == {"full"} else "partial"
    if "fail" in verdicts: return "fail", coverage
    if "warn" in verdicts: return "warn", coverage
    if "unknown" in verdicts or (verdicts and all(item == "unknown" for item in verdicts)):
        return "unknown", coverage
    return "pass", coverage
def _validate_tool_args(args: Mapping[str, object], schema: Mapping[str, object]) -> list[str]:
    errors: list[str] = []
    required = schema.get("required")
    if isinstance(required, (list, tuple)):
        for key in required:
            if str(key) not in args:
                errors.append(f"missing:{key}")
    properties = schema.get("properties")
    if isinstance(properties, Mapping):
        for key, value in args.items():
            spec = properties.get(key)
            if not isinstance(spec, Mapping):
                continue
            expected = str(spec.get("type") or "").lower()
            valid = {
                "object": isinstance(value, Mapping),
                "array": isinstance(value, (list, tuple)),
                "string": isinstance(value, str),
                "integer": isinstance(value, int) and not isinstance(value, bool),
                "number": isinstance(value, (int, float)) and not isinstance(value, bool),
                "boolean": isinstance(value, bool),
            }.get(expected)
            if valid is False:
                errors.append(f"type:{key}:expected_{expected}")
    return errors
def _llm_span_checks(events: Sequence[Mapping[str, object]]) -> dict[str, dict[str, object]]:
    payload: dict[str, object] = {}
    for event in events:
        item = event.get("payload")
        if isinstance(item, Mapping):
            payload.update({str(k): v for k, v in item.items()})
    evidence = [f"seq:{event.get('sequence')}" for event in events]
    checks: dict[str, dict[str, object]] = {}
    # 1) prompt context
    request_count = payload.get("request_message_count")
    if request_count is None:
        request_count = payload.get("input_message_count")
    request_digest = str(payload.get("request_digest") or "")
    request_messages = payload.get("request_messages")
    if request_count is None and isinstance(request_messages, (list, tuple)):
        request_count = len(request_messages)
    context_warning = bool(payload.get("context_dropped") or payload.get("context_incomplete"))
    if context_warning:
        checks["prompt_context"] = _span_check(
            "warn", "partial", evidence, "context sources were dropped or incomplete")
    elif isinstance(request_count, int):
        if request_count <= 0:
            checks["prompt_context"] = _span_check(
                "fail", "partial", evidence, "request contains zero messages")
        else:
            checks["prompt_context"] = _span_check(
                "pass", "full" if request_digest else "partial", evidence,
                "request context recorded" if request_digest else "request message count recorded; digest absent",
                request_message_count=request_count)
    else:
        checks["prompt_context"] = _span_check(
            "unknown", "missing", evidence, "prompt/request context not recorded")
    # 2) model parameters
    params: dict[str, object] = {}
    failures: list[str] = []
    warnings: list[str] = []
    for key in ("temperature", "top_p", "max_tokens", "max_output_tokens"):
        if key in payload and payload.get(key) is not None:
            params[key] = payload[key]
    temperature = params.get("temperature")
    if temperature is not None:
        try:
            value = float(str(temperature))
        except ValueError:
            failures.append("temperature_not_numeric")
        else:
            if not math.isfinite(value) or value < 0 or value > 2:
                failures.append("temperature_out_of_range")
            elif value > 1.5:
                warnings.append("temperature_high")
    top_p = params.get("top_p")
    if top_p is not None:
        try:
            value = float(str(top_p))
        except ValueError:
            failures.append("top_p_not_numeric")
        else:
            if not math.isfinite(value) or value <= 0 or value > 1:
                failures.append("top_p_out_of_range")
            elif value > 0.95:
                warnings.append("top_p_high")
    max_tokens = params.get("max_tokens", params.get("max_output_tokens"))
    if max_tokens is not None:
        try:
            value = int(str(max_tokens))
        except ValueError:
            failures.append("max_tokens_not_numeric")
        else:
            if value <= 0:
                failures.append("max_tokens_out_of_range")
    if failures:
        checks["model_parameters"] = _span_check(
            "fail", "full", evidence, ",".join(failures), **params)
    elif warnings:
        checks["model_parameters"] = _span_check(
            "warn", "full", evidence, ",".join(warnings), **params)
    elif params:
        checks["model_parameters"] = _span_check(
            "pass", "full" if "temperature" in params and "top_p" in params else "partial",
            evidence, "model parameters within range", **params)
    else:
        checks["model_parameters"] = _span_check(
            "unknown", "missing", evidence, "model parameters not recorded")
    # 3) output consistency
    message = payload.get("message")
    msg = message if isinstance(message, Mapping) else {}
    content = str(msg.get("content") or payload.get("content") or "")
    tool_calls = msg.get("tool_calls")
    has_tools = isinstance(tool_calls, list) and bool(tool_calls)
    outcome = str(payload.get("outcome") or "").lower()
    termination = str(payload.get("termination") or "").lower()
    error_kind = str(payload.get("error_kind") or payload.get("error_type") or "").lower()
    if outcome in {"failed", "error", "cancelled"} or error_kind:
        checks["output_consistency"] = _span_check(
            "fail", "full", evidence, f"model attempt failed: {error_kind or outcome}")
    elif termination in {"length", "max_tokens", "truncated"}:
        checks["output_consistency"] = _span_check(
            "warn", "full", evidence, "output truncated by max/length")
    elif not content.strip() and not has_tools:
        checks["output_consistency"] = _span_check(
            "fail", "full", evidence, "empty model output without tool calls")
    else:
        expected_digest = str(payload.get("expected_output_digest") or "")
        output_digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if expected_digest and expected_digest != output_digest:
            checks["output_consistency"] = _span_check(
                "fail", "full", evidence, "output digest does not match expected")
        elif str(payload.get("expected_format") or "").lower() == "json" and content:
            try:
                json.loads(content)
            except json.JSONDecodeError:
                checks["output_consistency"] = _span_check(
                    "fail", "full", evidence, "expected JSON output but parse failed")
            else:
                checks["output_consistency"] = _span_check(
                    "pass", "full", evidence, "JSON output matches expected format")
        elif str(payload.get("expected_content") or ""):
            expected = str(payload.get("expected_content"))
            checks["output_consistency"] = _span_check(
                "pass" if expected in content else "fail", "full", evidence,
                "output matches expected content" if expected in content
                else "output does not match expected content")
        else:
            checks["output_consistency"] = _span_check(
                "pass", "partial", evidence,
                "output non-empty; no expected oracle recorded")
    return checks
def _tool_span_checks(events: Sequence[Mapping[str, object]]) -> dict[str, dict[str, object]]:
    start_payload: dict[str, object] = {}
    end_payload: dict[str, object] = {}
    for event in events:
        payload = event.get("payload")
        if not isinstance(payload, Mapping):
            continue
        name = str(event.get("name") or "")
        if name == "tool_call_started":
            start_payload.update(dict(payload))
        elif name == "tool_call_completed":
            end_payload.update(dict(payload))
    payload = {**start_payload, **end_payload}
    evidence = [f"seq:{event.get('sequence')}" for event in events]
    start_call = start_payload.get("tool_call")
    end_call = end_payload.get("tool_call")
    start_map = start_call if isinstance(start_call, Mapping) else {}
    end_map = end_call if isinstance(end_call, Mapping) else {}
    name = str(start_map.get("name") or end_map.get("name") or "")
    diagnostics = end_payload.get("diagnostics")
    diag = diagnostics if isinstance(diagnostics, Mapping) else {}
    execution = end_payload.get("execution")
    exec_map = execution if isinstance(execution, Mapping) else {}
    error_kind = str(diag.get("error_kind") or exec_map.get("error_category") or "").lower()
    checks: dict[str, dict[str, object]] = {}
    # 1) function name
    if not name:
        checks["tool_name"] = _span_check("fail", "full", evidence, "tool name missing")
    elif error_kind == "tool_not_found" or "tool_not_found" in error_kind:
        checks["tool_name"] = _span_check("fail", "full", evidence, "tool not found")
    elif start_map.get("name") and end_map.get("name") and start_map.get("name") != end_map.get("name"):
        checks["tool_name"] = _span_check("fail", "full", evidence, "started/completed tool name mismatch")
    else:
        checks["tool_name"] = _span_check(
            "pass", "partial", evidence, f"tool name recorded: {name}; catalog snapshot not attached")
    # 2) arguments & schema
    raw_args = start_map.get("arguments")
    args: Mapping[str, Any] = raw_args if isinstance(raw_args, Mapping) else {}
    schema = payload.get("tool_schema") or payload.get("parameters") or payload.get("input_schema")
    schema_map = schema if isinstance(schema, Mapping) else {}
    invalid_kind = any(token in error_kind for token in (
        "schema_validation", "invalid_arguments", "schema_rejected", "invalid_parameters"))
    if "__invalid_arguments__" in args or invalid_kind:
        checks["arguments_validation"] = _span_check(
            "fail", "full", evidence, f"invalid tool arguments ({error_kind or 'invalid_json'})")
    elif not isinstance(args, Mapping) or (start_payload and not args and schema_map.get("required")):
        checks["arguments_validation"] = _span_check(
            "fail", "full", evidence, "tool arguments missing or not an object")
    elif schema_map:
        errors = _validate_tool_args(args, schema_map)
        checks["arguments_validation"] = _span_check(
            "fail" if errors else "pass", "full", evidence,
            ",".join(errors) if errors else "arguments conform to recorded schema",
            argument_count=len(args))
    else:
        checks["arguments_validation"] = _span_check(
            "pass", "partial", evidence, "arguments object recorded; schema not attached",
            argument_count=len(args))
    # 3) result expectation
    if not end_payload:
        checks["result_validation"] = _span_check("fail", "full", evidence, "tool call has no completion event")
    elif bool(end_payload.get("is_error")) or error_kind in {
            "invalid_result", "output_schema_validation", "schema_validation"}:
        checks["result_validation"] = _span_check(
            "fail", "full", evidence, f"tool execution error: {error_kind or 'is_error'}")
    elif str(exec_map.get("status") or "").lower() in {"failed", "failure", "error"}:
        checks["result_validation"] = _span_check(
            "fail", "full", evidence, f"tool execution status: {exec_map.get('status')}")
    else:
        expected_range = payload.get("expected_output_range")
        result_value = payload.get("result_value", end_payload.get("result_value"))
        if isinstance(expected_range, Mapping) and isinstance(result_value, (int, float)) and not isinstance(result_value, bool):
            lo = expected_range.get("min")
            hi = expected_range.get("max")
            out_of_range = (
                isinstance(lo, (int, float)) and result_value < lo
                or isinstance(hi, (int, float)) and result_value > hi)
            checks["result_validation"] = _span_check(
                "fail" if out_of_range else "pass", "full", evidence,
                "result outside expected range" if out_of_range else "result within expected range")
        else:
            checks["result_validation"] = _span_check(
                "pass", "partial", evidence,
                "tool completed successfully; expected result bounds not recorded")
    return checks
def _retrieval_span_checks(events: Sequence[Mapping[str, object]]) -> dict[str, dict[str, object]]:
    payload: dict[str, object] = {}
    for event in events:
        raw = event.get("payload")
        if isinstance(raw, Mapping):
            payload.update(dict(raw))
    evidence = [f"seq:{event.get('sequence')}" for event in events]
    checks: dict[str, dict[str, object]] = {}
    # 1) query quality
    query_chars = payload.get("query_chars")
    query_digest = str(payload.get("query_digest") or "")
    vector_norm = payload.get("query_vector_norm", payload.get("vector_norm"))
    vector_quality = payload.get("vector_quality", payload.get("query_vector_quality"))
    index_stale = bool(payload.get("index_stale"))
    failures: list[str] = []
    warnings: list[str] = []
    if isinstance(query_chars, (int, float)) and int(query_chars) <= 0:
        failures.append("empty_query")
    if vector_norm is not None:
        try:
            norm = float(str(vector_norm))
        except ValueError:
            failures.append("vector_norm_not_numeric")
        else:
            if not math.isfinite(norm) or norm <= 0:
                failures.append("vector_norm_nonpositive")
    if vector_quality is not None:
        try:
            quality = float(str(vector_quality))
        except ValueError:
            failures.append("vector_quality_not_numeric")
        else:
            if not math.isfinite(quality) or quality < -1 or quality > 1:
                failures.append("vector_quality_out_of_range")
            elif quality < 0.3:
                warnings.append("low_query_vector_quality")
    if index_stale:
        warnings.append("stale_index")
    has_vector_meta = vector_norm is not None or vector_quality is not None
    if failures:
        checks["query_quality"] = _span_check(
            "fail", "partial", evidence, ",".join(failures))
    elif warnings:
        checks["query_quality"] = _span_check(
            "warn", "full" if has_vector_meta else "partial", evidence, ",".join(warnings))
    elif has_vector_meta and (query_chars is not None or query_digest):
        checks["query_quality"] = _span_check(
            "pass", "full", evidence, "query and vector metadata within range")
    elif query_chars is not None or query_digest:
        checks["query_quality"] = _span_check(
            "unknown", "partial", evidence, "query recorded; vector quality metadata missing")
    else:
        checks["query_quality"] = _span_check(
            "unknown", "missing", evidence, "query/vector quality metadata not recorded")
    # 2) relevance
    docs = payload.get("document_ids")
    chunks = payload.get("chunk_ids")
    has_doc_metadata = "document_ids" in payload or "chunk_ids" in payload or "result_count" in payload
    doc_count = (len(docs) if isinstance(docs, (list, tuple)) else 0) + (
        len(chunks) if isinstance(chunks, (list, tuple)) else 0)
    raw_scores = payload.get("relevance_scores", payload.get("scores"))
    scores: list[float] = []
    if isinstance(raw_scores, (list, tuple)):
        for item in raw_scores:
            try:
                value = float(str(item))
            except ValueError:
                continue
            if math.isfinite(value):
                scores.append(value)
    elif raw_scores is not None:
        try:
            value = float(str(raw_scores))
            if math.isfinite(value):
                scores.append(value)
        except ValueError:
            pass
    top_score = payload.get("top_score")
    avg_score = payload.get("avg_score")
    if isinstance(top_score, (int, float)):
        scores.append(float(top_score))
    if isinstance(avg_score, (int, float)):
        scores.append(float(avg_score))
    if not has_doc_metadata:
        checks["relevance"] = _span_check("unknown", "missing", evidence, "retrieved document metadata not recorded")
    elif doc_count <= 0:
        checks["relevance"] = _span_check("fail", "full", evidence, "empty retrieval result")
    elif not scores:
        checks["relevance"] = _span_check(
            "unknown", "missing", evidence, "relevance scores not recorded",
            document_count=doc_count)
    else:
        max_score = max(scores)
        min_score = min(scores)
        if max_score < 0.3:
            checks["relevance"] = _span_check(
                "fail", "full", evidence, "all relevance scores below 0.3",
                max_score=max_score, min_score=min_score)
        elif max_score < 0.5 or min_score < 0:
            checks["relevance"] = _span_check(
                "warn", "full", evidence, "low relevance score detected",
                max_score=max_score, min_score=min_score)
        else:
            checks["relevance"] = _span_check(
                "pass", "full", evidence, "relevance scores above threshold",
                max_score=max_score, min_score=min_score)
    # 3) coverage of key aspects
    required = payload.get("required_aspects")
    covered = payload.get("covered_aspects")
    aspect_coverage = payload.get("aspect_coverage")
    if isinstance(required, (list, tuple)):
        required_set = {str(item) for item in required}
        if isinstance(covered, (list, tuple)):
            covered_set = {str(item) for item in covered}
            missing = sorted(required_set - covered_set)
            if missing:
                checks["aspect_coverage"] = _span_check(
                    "fail", "full", evidence,
                    "missing aspects: " + ",".join(missing[:10]),
                    required=len(required_set), covered=len(required_set & covered_set))
            else:
                checks["aspect_coverage"] = _span_check(
                    "pass", "full", evidence, "all required aspects covered",
                    required=len(required_set), covered=len(required_set))
        else:
            checks["aspect_coverage"] = _span_check(
                "unknown", "partial", evidence, "covered aspects not recorded")
    elif aspect_coverage is not None:
        try:
            ratio = float(str(aspect_coverage))
        except ValueError:
            checks["aspect_coverage"] = _span_check("fail", "full", evidence, "aspect_coverage not numeric")
        else:
            if not math.isfinite(ratio) or ratio < 0 or ratio > 1:
                checks["aspect_coverage"] = _span_check("fail", "full", evidence, "aspect_coverage out of range")
            elif ratio < 0.5:
                checks["aspect_coverage"] = _span_check("fail", "full", evidence, f"aspect coverage {ratio:.2f} < 0.5")
            elif ratio < 0.8:
                checks["aspect_coverage"] = _span_check("warn", "full", evidence, f"aspect coverage {ratio:.2f} < 0.8")
            else:
                checks["aspect_coverage"] = _span_check("pass", "full", evidence, f"aspect coverage {ratio:.2f}")
    else:
        checks["aspect_coverage"] = _span_check(
            "unknown", "missing", evidence, "aspect coverage metadata not recorded")
    return checks
