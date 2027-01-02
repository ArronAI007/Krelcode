"""Krelcode Web frontend hosted inside the CLI process lifecycle.

Importing this package does not start the local HTTP server.  Composition is
owned by the process host, keeping the Web UI parallel to the TUI while sharing
the same runtime observability contracts.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from krelcode.core.layout import WorkspaceLayout
from .event_filters import view_metadata
from .failure_bundle import (
    build_failure_bundle,
    build_failure_context_report,
)

__all__ = ["DiagnosisService", "build_diagnosis_report"]

# -- Evidence-based diagnosis layer (MAST / AgentRx / AgentDebug inspired) -----------

def _diag_seq(event: Mapping[str, object]) -> int:
    value = event.get("sequence")
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(str(value or 0))
    except ValueError:
        return 0


def _diag_name(event: Mapping[str, object]) -> str:
    return str(event.get("name") or "")


def _diag_payload(event: Mapping[str, object]) -> Mapping[str, Any]:
    payload = event.get("payload")
    return payload if isinstance(payload, Mapping) else {}


def _diag_digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        default=str).encode("utf-8")).hexdigest()[:24]


def _diag_tool_signature(event: Mapping[str, object]) -> tuple[str, str, str]:
    payload = _diag_payload(event)
    tool_call = payload.get("tool_call")
    call = tool_call if isinstance(tool_call, Mapping) else {}
    name = str(call.get("name") or "")
    args = call.get("arguments") if isinstance(call.get("arguments"), Mapping) else {}
    result = payload.get("content_chars") if "content_chars" in payload else payload.get("is_error")
    return name, _diag_digest(args), _diag_digest(result)


def _diagnosis_suggestions(finding_mode: str) -> tuple[str, str, str]:
    """Return (failure_class, strategy, suggestion) for a diagnosis mode."""
    mapping = {
        "repeated_tool_loop": (
            "repeated_exploration", "replan",
            "Stop repeating the same tool call; replan with new arguments or a different tool."),
        "no_progress": (
            "no_progress", "replan",
            "No new information/state was produced; narrow scope or replan the failing step."),
        "premature_termination": (
            "acceptance_failed", "repair",
            "Run acceptance/verification and satisfy required criteria before finishing."),
        "handoff_information_loss": (
            "business_gap", "escalate",
            "Include all required facts/constraints in the subagent handoff payload."),
        "reasoning_action_mismatch": (
            "internal", "replan",
            "Align the stated plan with the next tool action; verify intent before execution."),
        "policy_violation": (
            "policy_denied", "fail_closed",
            "Do not retry denied policy actions; adjust request or escalate for approval."),
        "tool_arguments_invalid": (
            "invalid_arguments", "repair",
            "Repair tool arguments against the schema before retrying."),
        "side_effect_unknown": (
            "side_effect_unknown", "query_side_effect",
            "Reconcile side-effect state with the authoritative source; do not auto-retry."),
        "acceptance_failed": (
            "acceptance_failed", "repair",
            "Review failed acceptance checks and repair the deliverable."),
    }
    return mapping.get(finding_mode, ("internal", "escalate", "Inspect evidence and escalate."))


def _collaboration_findings(events: Sequence[Mapping[str, object]]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    counts: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    tool_starts: dict[str, Mapping[str, Any]] = {}
    types_list: list[dict[str, Any]] = []
    for event in events:
        name = _diag_name(event)
        payload = _diag_payload(event)
        if name == "tool_call_started":
            call = payload.get("tool_call")
            call_map = call if isinstance(call, Mapping) else {}
            cid = str(call_map.get("id") or "")
            if cid:
                tool_starts[cid] = event
        elif name == "tool_call_completed":
            call = payload.get("tool_call")
            call_map = call if isinstance(call, Mapping) else {}
            cid = str(call_map.get("id") or "")
            start = tool_starts.get(cid, event)
            tool_name = str(call_map.get("name") or _diag_payload(start).get("tool_call", {}).get("name", "") if isinstance(_diag_payload(start).get("tool_call"), Mapping) else call_map.get("name") or "")
            start_call = _diag_payload(start).get("tool_call")
            if isinstance(start_call, Mapping):
                args = start_call.get("arguments") if isinstance(start_call.get("arguments"), Mapping) else {}
            else:
                args = {}
            result_sig = _diag_digest({
                "is_error": bool(payload.get("is_error")),
                "content_chars": payload.get("content_chars", 0),
                "status": (_diag_payload(event).get("execution") or {}).get("status")
                if isinstance(_diag_payload(event).get("execution"), Mapping) else "",
            })
            counts.setdefault((tool_name, _diag_digest(args), result_sig), []).append(event)
    for (tool_name, args_digest, result_digest), hits in counts.items():
        if len(hits) >= 3:
            first = hits[0]
            findings.append({
                "mode": "repeated_tool_loop", "family": "coordination",
                "sequence": _diag_seq(first), "span_id": str(first.get("span_id") or ""),
                "confidence": 0.85, "method": "deterministic",
                "evidence": [f"seq:{_diag_seq(item)}" for item in hits[:5]],
                "detail": f"{tool_name or 'tool'} repeated {len(hits)} times with same args/result digest",
                "tool_name": tool_name, "args_digest": args_digest,
                "result_digest": result_digest,
            })
    for event in events:
        name = _diag_name(event)
        payload = _diag_payload(event)
        if name == "run_finished":
            # premature termination is added by caller with acceptance context
            pass
        if name in {"subagent_spawned", "handoff_started", "agent_handoff"}:
            required = payload.get("required_facts")
            provided = payload.get("facts") or payload.get("handoff_facts")
            if isinstance(required, (list, tuple)) and isinstance(provided, (list, tuple)):
                missing = [str(item) for item in required if str(item) not in {str(x) for x in provided}]
                if missing:
                    findings.append({
                        "mode": "handoff_information_loss", "family": "coordination",
                        "sequence": _diag_seq(event), "span_id": str(event.get("span_id") or ""),
                        "confidence": 0.9, "method": "deterministic",
                        "evidence": [f"seq:{_diag_seq(event)}", *map(str, missing[:5])],
                        "detail": "handoff missing required facts: " + ", ".join(missing[:5]),
                    })
        if name == "llm_response_received":
            message = payload.get("message")
            msg = message if isinstance(message, Mapping) else {}
            text = str(msg.get("content") or "").lower()
            calls = msg.get("tool_calls")
            call_names = [str(dict(item).get("name") or "").lower() for item in calls] if isinstance(calls, list) else []
            for marker in ("will call ", "must call ", "next tool is "):
                if marker in text:
                    tail = text.split(marker, 1)[1].split(" ", 1)[0].strip(" .,:;`\"'")
                    if tail and call_names and tail not in call_names:
                        findings.append({
                            "mode": "reasoning_action_mismatch", "family": "coordination",
                            "sequence": _diag_seq(event), "span_id": str(event.get("span_id") or ""),
                            "confidence": 0.55, "method": "heuristic",
                            "evidence": [f"seq:{_diag_seq(event)}", f"stated:{tail}", f"called:{','.join(call_names)}"],
                            "detail": f"response mentioned {tail!r} but tool_calls used {call_names}",
                        })
                        break
    findings.sort(key=lambda item: (int(item.get("sequence") or 0), str(item.get("mode") or "")))
    return findings


def _constraint_checks(
    events: Sequence[Mapping[str, object]],
    findings: Sequence[Mapping[str, object]],
    contract: Mapping[str, object] | None,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    def add(constraint_id: str, source: str, verdict: str,
            event: Mapping[str, object] | None, detail: str = "") -> None:
        checks.append({
            "constraint_id": constraint_id, "source": source,
            "verdict": verdict, "method": "deterministic",
            "sequence": _diag_seq(event) if event is not None else 0,
            "span_id": str(event.get("span_id") or "") if event is not None else "",
            "evidence": [f"seq:{_diag_seq(event)}"] if event is not None else [],
            "detail": detail[:300],
        })
    for event in events:
        name = _diag_name(event)
        payload = _diag_payload(event)
        if name == "security_decision_recorded":
            security = payload.get("security")
            security_map = security if isinstance(security, Mapping) else payload
            decision = str(security_map.get("decision") or "").lower()
            if decision in {"deny", "denied", "block"}:
                add("policy.security", "security_decision", "violated", event, "security policy denied action")
            elif decision in {"allow", "allowed", "approve", "approved"}:
                add("policy.security", "security_decision", "passed", event, "security policy allowed action")
        elif name in {"permission_denied", "approval_resolved"}:
            decision = str(payload.get("decision") or "").lower()
            if name == "permission_denied" or decision in {"deny", "denied", "reject", "rejected"}:
                add("permission.approval", "approval", "violated", event, "permission/approval denied")
            elif decision in {"approve", "approved", "allow"}:
                add("permission.approval", "approval", "passed", event, "approval granted")
        elif name == "tool_call_completed":
            diagnostics = payload.get("diagnostics")
            diag = diagnostics if isinstance(diagnostics, Mapping) else {}
            err = str(diag.get("error_kind") or diag.get("error_category") or "").lower()
            if bool(payload.get("is_error")) and any(token in err for token in ("schema", "invalid_arguments", "invalid_result", "validation")):
                add("tool.arguments", "tool_schema", "violated", event, err or "invalid tool arguments")
            execution = payload.get("execution")
            exec_map = execution if isinstance(execution, Mapping) else {}
            side_status = str(exec_map.get("side_effect_status") or "").lower()
            if side_status == "unknown" or (bool(exec_map.get("side_effect_observed")) and bool(payload.get("is_error"))):
                add("side_effect.safety", "side_effect", "unknown", event,
                    "side effect result unknown/requires reconciliation")
            elif bool(exec_map.get("side_effect_observed")):
                add("side_effect.safety", "side_effect", "passed", event, "side effect observed and recorded")
        elif name == "acceptance_evaluated":
            acceptance = payload.get("acceptance")
            acc = acceptance if isinstance(acceptance, Mapping) else payload
            passed = acc.get("passed")
            status = str(acc.get("status") or "").lower()
            failed = passed is False or status in {"failed", "failure", "needs_review", "rejected"}
            add("acceptance.contract", "acceptance", "violated" if failed else "passed",
                event, str(acc.get("reason") or status))
        elif name in {"run_failed", "run_cancelled"}:
            add("run.terminal", "run", "violated", event, str(payload.get("reason") or name))
        elif name == "run_finished":
            if not any(_diag_name(item) == "acceptance_evaluated" for item in events) and contract and bool(contract.get("enforce_acceptance", False)):
                add("acceptance.contract", "agent_contract", "unknown", event,
                    "run finished without acceptance evidence")
    for finding in findings:
        mode = str(finding.get("mode") or "")
        if mode in {"repeated_tool_loop", "no_progress", "reasoning_action_mismatch"}:
            add("plan.progress", "coordination_detector", "violated", finding,
                str(finding.get("detail") or mode))
    if not checks:
        add("run.terminal", "run", "passed", None, "no deterministic violation observed")
    return checks


def build_diagnosis_report(
    events: Sequence[Mapping[str, object]],
    *,
    run_id: str = "",
    contract: Mapping[str, object] | None = None,
) -> dict[str, Any]:
    """Deterministic diagnosis over facts; never executes models or tools."""
    ordered = sorted((dict(item) for item in events), key=lambda item: _diag_seq(item))
    failure = build_failure_context_report(ordered, run_id=run_id, before=20, after=10)
    findings = _collaboration_findings(ordered)
    # Premature termination: finished run while acceptance failed or no acceptance evidence.
    acceptance_events = [item for item in ordered if _diag_name(item) == "acceptance_evaluated"]
    if any(_diag_name(item) == "run_finished" for item in ordered):
        if acceptance_events:
            last_acc = _diag_payload(acceptance_events[-1]).get("acceptance")
            acc_map = last_acc if isinstance(last_acc, Mapping) else _diag_payload(acceptance_events[-1])
            if (acc_map.get("passed") is False
                    or str(acc_map.get("status") or "").lower() in {"failed", "failure", "needs_review", "rejected"}):
                findings.append({
                    "mode": "premature_termination", "family": "verification",
                    "sequence": _diag_seq(acceptance_events[-1]),
                    "span_id": str(acceptance_events[-1].get("span_id") or ""),
                    "confidence": 0.9, "method": "deterministic",
                    "evidence": [f"seq:{_diag_seq(acceptance_events[-1])}"],
                    "detail": "run finished while acceptance checks were not passed",
                })
        elif contract and bool(contract.get("enforce_acceptance", False)):
            findings.append({
                "mode": "premature_termination", "family": "verification",
                "sequence": _diag_seq(ordered[-1]) if ordered else 0,
                "span_id": str(ordered[-1].get("span_id") or "") if ordered else "",
                "confidence": 0.6, "method": "deterministic",
                "evidence": [f"seq:{_diag_seq(ordered[-1])}"] if ordered else [],
                "detail": "enforced contract run finished without acceptance evidence",
            })
    findings.sort(key=lambda item: (int(item.get("sequence") or 0), str(item.get("mode") or "")))
    checks = _constraint_checks(ordered, findings, contract)
    violations = [item for item in checks if item.get("verdict") in {"violated", "unknown"}]
    candidates: list[dict[str, Any]] = []
    for finding in findings:
        failure_class, strategy, suggestion = _diagnosis_suggestions(str(finding.get("mode") or ""))
        candidates.append({
            "mode": finding.get("mode"), "family": finding.get("family"),
            "sequence": finding.get("sequence"), "span_id": finding.get("span_id"),
            "confidence": finding.get("confidence"), "method": finding.get("method"),
            "failure_class": failure_class, "strategy": strategy,
            "suggestion": suggestion, "evidence": finding.get("evidence", []),
        })
    for check in violations:
        mode = {
            "policy.security": "policy_violation",
            "tool.arguments": "tool_arguments_invalid",
            "side_effect.safety": "side_effect_unknown",
            "acceptance.contract": "acceptance_failed",
            "permission.approval": "policy_violation",
            "run.terminal": "internal",
            "plan.progress": "no_progress",
        }.get(str(check.get("constraint_id") or ""), "internal")
        failure_class, strategy, suggestion = _diagnosis_suggestions(mode)
        candidates.append({
            "mode": str(check.get("constraint_id") or "constraint"),
            "family": "constraint", "sequence": check.get("sequence"),
            "span_id": check.get("span_id"), "confidence": 0.8,
            "method": "constraint_validation", "failure_class": failure_class,
            "strategy": strategy, "suggestion": suggestion,
            "evidence": check.get("evidence", []),
            "detail": check.get("detail", ""),
        })
    # Earliest, non-symptom candidate is the root; later events are symptoms.
    candidates.sort(key=lambda item: (int(item.get("sequence") or 0), str(item.get("mode") or "")))
    critical = None
    if candidates:
        earliest = candidates[0]
        critical = {
            "sequence": earliest.get("sequence"),
            "span_id": earliest.get("span_id"),
            "mode": earliest.get("mode"),
            "failure_class": earliest.get("failure_class"),
            "method": earliest.get("method"),
            "confidence": earliest.get("confidence"),
            "evidence": earliest.get("evidence", []),
        }
    root = candidates[0] if candidates else None
    symptoms = [
        {**item, "caused_by": root.get("mode") if root else ""}
        for item in candidates[1:8]
    ] if root is not None else []
    suggestions: list[dict[str, Any]] = []
    seen_modes: set[str] = set()
    for item in candidates:
        key = str(item.get("mode") or "")
        if key in seen_modes:
            continue
        seen_modes.add(key)
        suggestions.append({
            "mode": key, "failure_class": item.get("failure_class"),
            "strategy": item.get("strategy"), "suggestion": item.get("suggestion"),
            "evidence": item.get("evidence", []),
        })
    siblings: list[str] = []
    span_ids = {str(item.get("span_id") or "") for item in ordered if item.get("span_id")}
    critical_span = str(critical.get("span_id") or "") if critical else ""
    if critical_span:
        siblings = sorted(span_ids - {critical_span})[:50]
    rerun_plan = {
        "schema": "diagnosis-rerun-plan-v1",
        "modes": ["plan_only", "replay_recorded", "simulated", "live"],
        "default_mode": "plan_only",
        "target_sequence": critical.get("sequence") if critical else None,
        "target_span_id": critical_span,
        "freeze_span_ids": siblings,
        "approval_required": True,
        "requires_isolated_workspace": True,
        "side_effect_review_required": any(
            item.get("constraint_id") == "side_effect.safety"
            and item.get("verdict") in {"violated", "unknown"}
            for item in checks),
        "note": "live rerun must use isolated workspace and side-effect reconciliation; plan_only is default",
    }
    failure_info = failure.get("failure")
    failure_name = str(failure_info.get("name") or "") if isinstance(failure_info, Mapping) else ""
    window_info = failure.get("window")
    window_truncated = bool(window_info.get("truncated")) if isinstance(window_info, Mapping) else False
    families = {
        "coordination": [item for item in findings if item.get("family") == "coordination"],
        "verification": [item for item in findings if item.get("family") == "verification"],
        "constraint": violations,
        "technical": [item for item in checks if item.get("verdict") == "violated"],
    }
    return {
        "schema": "diagnosis-v1",
        "analysis_level": "trace",
        "run_id": run_id,
        "critical": critical,
        "root_cause_candidates": candidates[:12],
        "symptoms": symptoms,
        "constraint_checks": checks,
        "collaboration_findings": findings,
        "failure_families": families,
        "recovery_suggestions": suggestions,
        "rerun_plan": rerun_plan,
        "failure_context": {
            "found": failure.get("found"),
            "failure": failure_name,
        },
        "view": view_metadata(
            view_kind="derived", schema_version="diagnosis-v1",
            source="failure_context+constraint_checks",
            event_count=len(ordered),
            event_cursor=_diag_seq(ordered[-1]) if ordered else 0,
            truncated=window_truncated,
            derived=True, lossy=True,
            canonical_source="observability_events",
            filters={"run_id": run_id, "diagnosis": True}),
    }


class DiagnosisService:
    """Read-only diagnosis + scrubbed regression-case export."""

    def __init__(self, workspace_root: Path) -> None:
        self.workspace_root = Path(workspace_root).expanduser().resolve()
        self.layout = WorkspaceLayout.for_workspace(self.workspace_root)

    def diagnose_run(
        self,
        run_id: str,
        events: Sequence[Mapping[str, object]],
        *,
        contract: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        return build_diagnosis_report(events, run_id=run_id, contract=contract)

    def export_regression(
        self,
        run_id: str,
        events: Sequence[Mapping[str, object]],
        *,
        contract: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        report = self.diagnose_run(run_id, events, contract=contract)
        bundle = build_failure_bundle(
            run_id=run_id, events=events,
            manifest={"run_id": run_id},
            metrics={},
            max_events_per_trace=200, max_payload_chars=100_000,
        )
        case_id = f"case-{self._safe(run_id)}-{hashlib.sha256(json.dumps(report, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()[:12]}"
        record = {
            "schema": "regression-case-v1",
            "case_id": case_id,
            "created_at": time.time(),
            "run_id": run_id,
            "diagnosis": report,
            "failure_bundle": bundle,
            "view": view_metadata(
                view_kind="lossy", schema_version="regression-case-v1",
                source="observability_events", event_count=len(events),
                truncated=True, derived=True, lossy=True,
                filters={"run_id": run_id, "scrubbed": True}),
        }
        directory = self.layout.observability / "regression-cases"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{case_id}.json"
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
        return {"case_id": case_id, "path": str(path),
                "schema": "regression-case-v1", "view": record["view"]}

    def plan_repair(
        self,
        run_id: str,
        events: Sequence[Mapping[str, object]],
        *,
        contract: Mapping[str, object] | None = None,
        edit: str = "",
        instruction: str = "",
        persist: bool = True,
    ) -> dict[str, object]:
        report = self.diagnose_run(run_id, events, contract=contract)
        critical = report.get("critical")
        critical_map = critical if isinstance(critical, Mapping) else {}
        digest = hashlib.sha256(json.dumps(
            {"run_id": run_id, "critical": critical_map,
             "edit": edit, "instruction": instruction},
            sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        ).hexdigest()[:12]
        fix_id = f"fix-{self._safe(run_id)}-{digest}"
        rerun = report.get("rerun_plan")
        rerun_map = rerun if isinstance(rerun, Mapping) else {}
        plan: dict[str, object] = {
            "schema": "repair-plan-v1",
            "fix_id": fix_id,
            "run_id": run_id,
            "created_at": time.time(),
            "status": "planned",
            "target": dict(critical_map),
            "mutation": {
                "type": "replace_step_input" if edit else "resume_with_instruction",
                "edit": edit, "instruction": instruction,
            },
            "modes": ["plan_only", "replay_recorded", "simulated", "live"],
            "default_mode": "plan_only",
            "approval_required": True,
            "requires_isolated_workspace": True,
            "side_effect_review_required": bool(
                rerun_map.get("side_effect_review_required", False)),
            "execution_requires": [
                "approval", "isolated_workspace", "side_effect_reconciliation"],
            "diagnosis": report,
            "view": view_metadata(
                view_kind="derived", schema_version="repair-plan-v1",
                source="diagnosis", event_count=len(events),
                derived=True, lossy=True, canonical_source="observability_events",
                filters={"run_id": run_id, "fix_id": fix_id}),
        }
        if persist:
            directory = self.layout.observability / "repairs"
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{fix_id}.json"
            path.write_text(json.dumps(plan, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
            try:
                path.chmod(0o600)
            except OSError:
                pass
            plan["artifact_path"] = str(path)
        return plan

    def validate_repair(
        self,
        run_id: str,
        baseline_events: Sequence[Mapping[str, object]],
        *,
        candidate_events: Sequence[Mapping[str, object]] | None = None,
        candidate_run_id: str = "",
        contract: Mapping[str, object] | None = None,
        edit: str = "",
        instruction: str = "",
        executor: object | None = None,
        approval: bool = False,
        candidate_source: str = "submitted_candidate_events",
        persist: bool = True,
    ) -> dict[str, object]:
        plan = self.plan_repair(
            run_id, baseline_events, contract=contract, edit=edit,
            instruction=instruction, persist=False)
        fix_id = str(plan.get("fix_id") or "")
        before_diag = plan.get("diagnosis")
        before_map = before_diag if isinstance(before_diag, Mapping) else {}
        before = _validation_metrics(baseline_events, before_map)

        def result(
            status: str,
            fix_validated: bool | None,
            *,
            after: Mapping[str, object] | None = None,
            reason: str = "",
            errors: Sequence[str] = (),
            evidence: Mapping[str, object] | None = None,
        ) -> dict[str, object]:
            after_map = dict(after) if isinstance(after, Mapping) else None
            report: dict[str, object] = {
                "schema": "repair-validation-v1",
                "fix_id": fix_id,
                "run_id": run_id,
                "candidate_run_id": candidate_run_id,
                "validation_status": status,
                "fix_validated": fix_validated,
                "reason": reason,
                "candidate_source": candidate_source,
                "before": before,
                "after": after_map,
                "deltas": _validation_deltas(before, after_map),
                "errors": list(errors),
                "plan": plan,
                "evidence": dict(evidence or {}),
                "created_at": time.time(),
                "view": view_metadata(
                    view_kind="derived", schema_version="repair-validation-v1",
                    source=candidate_source, event_count=len(baseline_events),
                    derived=True, lossy=True,
                    canonical_source="observability_events",
                    filters={"run_id": run_id, "candidate_run_id": candidate_run_id,
                             "fix_id": fix_id}),
            }
            if persist:
                directory = self.layout.observability / "validations"
                directory.mkdir(parents=True, exist_ok=True)
                path = directory / f"{fix_id}.json"
                path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
                try:
                    path.chmod(0o600)
                except OSError:
                    pass
                report["artifact_path"] = str(path)
            return report

        if executor is not None:
            if bool(plan.get("approval_required")) and not approval:
                return result("awaiting_approval", None,
                              reason="live execution requires explicit approval")
            try:
                execution = executor(plan)  # type: ignore[operator]
            except Exception as exc:
                return result("failed", False, reason="executor failed",
                              errors=[f"{type(exc).__name__}: {exc}"])
            if isinstance(execution, Mapping):
                raw_events = execution.get("candidate_events")
                if isinstance(raw_events, (list, tuple)):
                    candidate_events = [dict(item) for item in raw_events if isinstance(item, Mapping)]
                candidate_run_id = str(execution.get("candidate_run_id") or candidate_run_id)
                candidate_source = "executor"
            else:
                return result("inconclusive", None, reason="executor returned no evidence",
                              errors=["executor_no_evidence"])
        if candidate_events is None:
            return result("not_run", None,
                          reason="no candidate events or executor provided; plan only")
        if not candidate_events:
            return result("inconclusive", None,
                          reason="candidate evidence is empty",
                          errors=["empty_candidate_events"])
        after_diag = self.diagnose_run(
            candidate_run_id or run_id, candidate_events, contract=contract)
        after = _validation_metrics(candidate_events, after_diag)
        status, fix_validated, reason = _validation_verdict(before, after)
        return result(
            status, fix_validated, after=after, reason=reason,
            evidence={
                "baseline_event_count": len(baseline_events),
                "candidate_event_count": len(candidate_events),
                "baseline_critical": before_map.get("critical"),
                "candidate_critical": after_diag.get("critical"),
                "baseline_constraint_issues": before.get("constraint_violations"),
                "candidate_constraint_issues": after.get("constraint_violations"),
            })

    def diagnose_session(self, session_id: str) -> dict[str, object]:
        runs: list[dict[str, Any]] = []
        root = self.layout.observability_runs
        for manifest_path in sorted(root.glob("*/manifest.json")) if root.is_dir() else []:
            try: manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError): continue
            if not isinstance(manifest, Mapping) or str(manifest.get("session_id") or "") != session_id: continue
            run_id = str(manifest.get("run_id") or manifest_path.parent.name)
            events: list[Mapping[str, Any]] = []; events_path = manifest_path.parent / "events.jsonl"
            if events_path.is_file():
                for line in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    try: raw = json.loads(line) if line.strip() else None
                    except json.JSONDecodeError: continue
                    if isinstance(raw, Mapping): events.append(raw)
            run_report = build_diagnosis_report(events, run_id=run_id)
            runs.append({"run_id": run_id, "started_at": float(str(manifest.get("started_at") or 0.0)), "metrics": _validation_metrics(events, run_report), "critical": run_report.get("critical"), "report": run_report, "events": events})
        runs.sort(key=lambda item: (float(str(item.get("started_at") or 0.0)), str(item.get("run_id") or "")))
        mode_counts: dict[str, int] = {}; class_by_mode: dict[str, str] = {}
        constraint_counts: dict[str, int] = {}; suggestions: dict[str, dict[str, object]] = {}
        for entry in runs:
            raw_report = entry.get("report")
            entry_report: Mapping[str, Any] = raw_report if isinstance(raw_report, Mapping) else {}
            for item in entry_report.get("root_cause_candidates", []) if isinstance(entry_report.get("root_cause_candidates"), list) else []:
                if isinstance(item, Mapping):
                    mode = str(item.get("mode") or "unknown")
                    mode_counts[mode] = mode_counts.get(mode, 0) + 1
                    class_by_mode.setdefault(mode, str(item.get("failure_class") or ""))
            for check in entry_report.get("constraint_checks", []) if isinstance(entry_report.get("constraint_checks"), list) else []:
                if isinstance(check, Mapping) and check.get("verdict") in {"violated", "unknown"}:
                    cid = str(check.get("constraint_id") or "constraint")
                    constraint_counts[cid] = constraint_counts.get(cid, 0) + 1
            for item in entry_report.get("recovery_suggestions", []) if isinstance(entry_report.get("recovery_suggestions"), list) else []:
                if isinstance(item, Mapping) and item.get("mode"):
                    suggestions.setdefault(str(item.get("mode")), dict(item))
        failing = [entry for entry in runs if entry.get("critical")]; session_critical = None
        if failing:
            crit = failing[0].get("critical")
            session_critical = {"run_id": failing[0].get("run_id"), "started_at": failing[0].get("started_at"), **(dict(crit) if isinstance(crit, Mapping) else {}), "scope": "session"}
        failed_runs = sum(1 for entry in runs if isinstance(entry.get("metrics"), Mapping) and not bool(entry["metrics"].get("run_succeeded")))
        recurring = [{"mode": mode, "count": count, "failure_class": class_by_mode.get(mode, ""), "recurring": count > 1} for mode, count in sorted(mode_counts.items(), key=lambda pair: (-pair[1], pair[0]))]
        event_count = sum(int(str(entry["metrics"].get("event_count") or 0)) for entry in runs if isinstance(entry.get("metrics"), Mapping))
        from krelcode.state.session.checkpoint import build_session_evolution_checks
        evolution = build_session_evolution_checks(session_id, runs)
        return {
            "schema": "session-diagnosis-v1", "analysis_level": "session", "session_id": session_id,
            "run_count": len(runs), "failed_run_count": failed_runs, "succeeded_run_count": len(runs) - failed_runs,
            "session_critical": session_critical,
            "runs": [{"run_id": e.get("run_id"), "started_at": e.get("started_at"), "metrics": e.get("metrics"), "critical": e.get("critical")} for e in runs],
            "root_cause_candidates": [suggestions[m] for m in sorted(suggestions, key=lambda m: (-mode_counts.get(m, 0), m))][:12],
            "recurring_patterns": recurring, "constraint_issue_counts": dict(sorted(constraint_counts.items())),
            "recovery_suggestions": list(suggestions.values())[:12],
            "checks": evolution["checks"], "verdict": evolution["verdict"], "coverage": evolution["coverage"],
            "view": view_metadata(view_kind="derived", schema_version="session-diagnosis-v1", source="session_observability_runs",
                                  event_count=event_count, truncated=len(runs) > 100, derived=True, lossy=True,
                                  canonical_source="observability_events", filters={"session_id": session_id}),
        }

    @staticmethod
    def _safe(value: str) -> str:
        safe = "".join(ch for ch in str(value or "") if ch.isalnum() or ch in "-_.")
        return safe.strip(".") or "run"


def _validation_metrics(
    events: Sequence[Mapping[str, object]],
    diagnosis: Mapping[str, object],
) -> dict[str, object]:
    ordered = sorted((dict(item) for item in events), key=_diag_seq)
    run_finished = any(_diag_name(item) == "run_finished" for item in ordered)
    run_failed = any(_diag_name(item) in {"run_failed", "run_cancelled"} for item in ordered)
    acceptances = [item for item in ordered if _diag_name(item) == "acceptance_evaluated"]
    acceptance_passed: bool | None = None
    if acceptances:
        last_payload = _diag_payload(acceptances[-1])
        acc = last_payload.get("acceptance")
        acc_map = acc if isinstance(acc, Mapping) else last_payload
        passed = acc_map.get("passed")
        status = str(acc_map.get("status") or "").lower()
        if passed is True or status == "passed":
            acceptance_passed = True
        elif passed is False or status in {"failed", "failure", "needs_review", "rejected"}:
            acceptance_passed = False
    checks = diagnosis.get("constraint_checks")
    constraint_violations = sum(
        1 for item in (checks if isinstance(checks, list) else [])
        if isinstance(item, Mapping) and item.get("verdict") in {"violated", "unknown"})
    findings = diagnosis.get("collaboration_findings")
    finding_count = len(findings) if isinstance(findings, list) else 0
    errors = 0
    tool_errors = 0
    llm_errors = 0
    for event in ordered:
        name = _diag_name(event)
        payload = _diag_payload(event)
        if str(event.get("kind") or "") == "error" or name in {
                "error_occurred", "error_classified", "run_failed"}:
            errors += 1
        if name == "tool_call_completed" and bool(payload.get("is_error")):
            tool_errors += 1
        if name == "llm_attempt_completed":
            outcome = str(payload.get("outcome") or "").lower()
            if outcome not in {"", "completed", "success", "succeeded"} or payload.get("error_kind"):
                llm_errors += 1
    return {
        "run_finished": run_finished,
        "run_succeeded": bool(run_finished and not run_failed),
        "run_failed": run_failed,
        "acceptance_passed": acceptance_passed,
        "constraint_violations": constraint_violations,
        "collaboration_findings": finding_count,
        "error_events": errors,
        "tool_errors": tool_errors,
        "llm_errors": llm_errors,
        "event_count": len(ordered),
    }


def _validation_deltas(
    before: Mapping[str, object], after: Mapping[str, object] | None,
) -> dict[str, object]:
    if after is None:
        return {}
    deltas: dict[str, object] = {}
    for key in (
        "constraint_violations", "collaboration_findings", "error_events",
        "tool_errors", "llm_errors",
    ):
        try:
            deltas[key] = int(str(after.get(key) or 0)) - int(str(before.get(key) or 0))
        except ValueError:
            deltas[key] = 0
    deltas["acceptance"] = f"{before.get('acceptance_passed')} -> {after.get('acceptance_passed')}"
    deltas["run_succeeded"] = f"{before.get('run_succeeded')} -> {after.get('run_succeeded')}"
    return deltas


def _validation_verdict(
    before: Mapping[str, object], after: Mapping[str, object],
) -> tuple[str, bool | None, str]:
    before_ok = bool(before.get("run_succeeded")) and (
        before.get("acceptance_passed") is True
        or (before.get("acceptance_passed") is None
            and int(str(before.get("constraint_violations") or 0)) == 0
            and int(str(before.get("error_events") or 0)) == 0))
    after_ok = bool(after.get("run_succeeded")) and (
        after.get("acceptance_passed") is True
        or (after.get("acceptance_passed") is None
            and int(str(after.get("constraint_violations") or 0)) == 0
            and int(str(after.get("error_events") or 0)) == 0))
    if after.get("run_failed") or after.get("acceptance_passed") is False:
        return "failed", False, "candidate run failed or acceptance failed"
    if after_ok and not before_ok:
        return "verified", True, "candidate succeeded where baseline did not"
    if after_ok and before_ok:
        return "inconclusive", None, "candidate succeeded but baseline also succeeded; no failure fixed"
    if not after_ok and before_ok:
        return "failed", False, "candidate regressed relative to baseline"
    after_issues = (int(str(after.get("constraint_violations") or 0))
                    + int(str(after.get("error_events") or 0))
                    + int(str(after.get("collaboration_findings") or 0)))
    before_issues = (int(str(before.get("constraint_violations") or 0))
                     + int(str(before.get("error_events") or 0))
                     + int(str(before.get("collaboration_findings") or 0)))
    if after_issues < before_issues:
        return "inconclusive", None, "candidate reduced issues but did not prove completion"
    if after_issues > before_issues:
        return "failed", False, "candidate introduced more issues than baseline"
    return "inconclusive", None, "no measurable improvement or regression"
