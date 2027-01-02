"""Optional evidence-grounded LLM-as-a-Judge advisory layer.

Judge output is derived, lossy and non-authoritative: it never mutates events,
never changes deterministic verdicts, never blocks repair, and never enters the
synchronous turn loop.  Callers must opt in explicitly (config/API/service).
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

from krelcode.core.fsutils import DerivedResultStore, run_providers_parallel
from krelcode.core.layout import WorkspaceLayout

JUDGE_HARD_MAX_CALLS_PER_RUN = 100
DEFAULT_JUDGE_PROVIDER = "rubric"
DEFAULT_PROMPT_VERSION = "judge-v1"


class JudgeError(RuntimeError):
    """LLM Judge request/validation error (visible, non-authoritative)."""

    def __init__(self, message: str, *, code: str = "judge_error") -> None:
        super().__init__(message)
        self.code = code


class JudgeProvider(Protocol):
    """Replaceable Judge provider protocol (deterministic or model-backed)."""

    name: str

    def judge(self, packet: Mapping[str, object]) -> Mapping[str, object]:
        ...


class RubricJudgeProvider:
    """Deterministic offline fallback; never calls a model or network."""
    name = "rubric-v1"
    version = "1"
    def judge(self, packet: Mapping[str, object]) -> Mapping[str, object]:
        diagnosis = packet.get("diagnosis")
        report = diagnosis if isinstance(diagnosis, Mapping) else {}
        findings: list[dict[str, object]] = []
        ranked: list[dict[str, object]] = []
        for item in report.get("collaboration_findings", []) if isinstance(report.get("collaboration_findings"), list) else []:
            if not isinstance(item, Mapping):
                continue
            mode = str(item.get("mode") or "")
            if not mode:
                continue
            findings.append({
                "mode": mode,
                "category": str(item.get("family") or "coordination"),
                "sequence": item.get("sequence"),
                "span_id": item.get("span_id"),
                "confidence": item.get("confidence", 0.5),
                "evidence_refs": list(item.get("evidence") or []),
                "rationale": str(item.get("detail") or mode),
            })
        for check in report.get("constraint_checks", []) if isinstance(report.get("constraint_checks"), list) else []:
            if not isinstance(check, Mapping) or check.get("verdict") == "passed":
                continue
            findings.append({
                "mode": str(check.get("constraint_id") or "constraint"),
                "category": "constraint",
                "sequence": check.get("sequence"),
                "span_id": check.get("span_id"),
                "confidence": 0.75,
                "evidence_refs": list(check.get("evidence") or []),
                "rationale": str(check.get("detail") or "constraint issue"),
            })
        for item in report.get("root_cause_candidates", []) if isinstance(report.get("root_cause_candidates"), list) else []:
            if not isinstance(item, Mapping):
                continue
            ranked.append({
                "mode": str(item.get("mode") or "unknown"),
                "sequence": item.get("sequence"),
                "span_id": item.get("span_id"),
                "confidence": item.get("confidence", 0.5),
                "evidence_refs": list(item.get("evidence") or []),
                "reason": str(item.get("detail") or item.get("suggestion") or ""),
            })
        proposed: list[dict[str, object]] = []
        critical = report.get("critical") if isinstance(report, Mapping) else None
        if isinstance(critical, Mapping) and critical.get("mode"):
            proposed.append({"constraint_id": "judge.no-terminal-failure",
                             "kind": "event_absent", "event_name": "run_failed"})
        return {"findings": findings[:20], "ranked_root_causes": ranked[:12],
                "proposed_constraints": proposed}
class DiagnosisJudgeService:
    """Evidence-grounded, cached, budgeted advisory judge over diagnosis data.
    The judge never mutates events, never changes authoritative verdicts and
    rejects findings without valid evidence references.
    """
    PROMPT_VERSION = DEFAULT_PROMPT_VERSION
    ALLOWED_MODES = frozenset({
        "reasoning_action_mismatch", "premature_termination", "repeated_tool_loop",
        "handoff_information_loss", "no_progress", "goal_drift",
        "context_forgetting", "behavior_consistency", "cumulative_errors",
        "prompt_context", "output_consistency", "aspect_coverage",
        "policy.security", "permission.approval", "tool.arguments",
        "side_effect.safety", "acceptance.contract", "plan.progress",
        "run.terminal", "root_cause", "constraint",
    })
    def __init__(
        self,
        workspace_root: Path,
        *,
        enabled: bool = False,
        provider: JudgeProvider | None = None,
        provider_spec: str | None = None,
        prompt_version: str | None = None,
        max_calls_per_run: int = 5,
        cache_ttl_seconds: int = 3600,
        timeout_seconds: float = 5.0,
        redactor: object | None = None,
        audit_enabled: bool = True,
    ) -> None:
        self.workspace_root = Path(workspace_root).expanduser().resolve()
        self.layout = WorkspaceLayout.for_workspace(self.workspace_root)
        self.enabled = bool(enabled)
        self.provider_spec = str(provider_spec or DEFAULT_JUDGE_PROVIDER).strip() or DEFAULT_JUDGE_PROVIDER
        self.provider = provider if provider is not None else resolve_judge_provider(self.provider_spec)
        self.provider_name = str(getattr(self.provider, "name", "") or type(self.provider).__name__)
        self.provider_version = str(getattr(self.provider, "version", "1") or "1")
        self.prompt_version = str(prompt_version or self.PROMPT_VERSION).strip() or self.PROMPT_VERSION
        requested_max = max(1, int(max_calls_per_run))
        self.budget_hard_cap = JUDGE_HARD_MAX_CALLS_PER_RUN
        self.budget_clamped = requested_max > self.budget_hard_cap
        self.max_calls_per_run = min(requested_max, self.budget_hard_cap)
        self.cache_ttl_seconds = max(0, int(cache_ttl_seconds))
        self.timeout_seconds = max(0.1, float(timeout_seconds))
        self.redactor = redactor
        self.audit_enabled = bool(audit_enabled)
        self.last_audit_error = ""
        self.cache_root = self.layout.observability / "judgements"
        self.budget_root = self.cache_root / "budget"
        self.audit_path = self.cache_root / "audit.jsonl"
        self.result_store = DerivedResultStore(
            self.cache_root, budget_root=self.budget_root,
            max_calls_per_run=self.max_calls_per_run,
            cache_ttl_seconds=self.cache_ttl_seconds)

    def _audit(
        self,
        run_id: str,
        *,
        cache_key: str,
        source_digest: str = "",
        outcome: str,
        cached: bool = False,
        budget_used: int = 0,
        error_code: str = "",
    ) -> dict[str, object]:
        if not self.audit_enabled:
            return {"enabled": False, "logged": False, "error": ""}
        record = {
            "schema": "judge-audit-v1", "timestamp": time.time(), "run_id": run_id,
            "provider": self.provider_name, "provider_version": self.provider_version,
            "prompt_version": self.prompt_version, "source_digest": source_digest,
            "cache_key": cache_key, "cached": bool(cached), "outcome": outcome,
            "budget_used": int(budget_used), "max_calls_per_run": self.max_calls_per_run,
            "hard_cap": self.budget_hard_cap, "error_code": error_code,
        }
        try:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
            try:
                self.audit_path.chmod(0o600)
            except OSError:
                pass
            return {"enabled": True, "logged": True, "error": ""}
        except OSError as exc:
            self.last_audit_error = f"{type(exc).__name__}: {exc}"
            return {"enabled": True, "logged": False, "error": self.last_audit_error}
    def _evidence(self, run_id: str, events: Sequence[Mapping[str, object]],
                  diagnosis: Mapping[str, object]) -> tuple[dict[str, object], set[str], dict[int, str]]:
        ordered = sorted((dict(e) for e in events if isinstance(e, Mapping)),
                         key=lambda e: int(str(e.get("sequence") or 0) or 0))
        valid_refs: set[str] = set(); seq_to_span: dict[int, str] = {}
        samples: list[dict[str, object]] = []
        allowed_payload = {"is_error", "error", "error_kind", "error_category", "outcome", "termination",
                           "status", "decision", "reason", "step", "attempt_index", "model", "provider",
                           "tool_name", "passed", "failure_class", "strategy", "retryable"}
        for event in ordered:
            seq = int(str(event.get("sequence") or 0) or 0)
            span = str(event.get("span_id") or "")
            if seq: valid_refs.add(f"seq:{seq}")
            if span: valid_refs.add(f"span:{span}")
            if event.get("event_id"): valid_refs.add(f"event:{event.get('event_id')}")
            seq_to_span[seq] = span
            raw_payload = event.get("payload")
            payload: Mapping[str, Any] = raw_payload if isinstance(raw_payload, Mapping) else {}
            projected = {}
            for key in sorted(allowed_payload):
                if key in payload:
                    value = payload.get(key)
                    if isinstance(value, (str, int, float, bool)) or value is None:
                        projected[key] = str(value)[:200] if isinstance(value, str) else value
            samples.append({"sequence": seq, "name": str(event.get("name") or ""),
                            "span_id": span, "payload": projected})
        report: Mapping[str, Any] = diagnosis if isinstance(diagnosis, Mapping) else {}
        raw_roots = report.get("root_cause_candidates")
        raw_checks = report.get("constraint_checks")
        raw_findings = report.get("collaboration_findings")
        summary = {
            "critical": report.get("critical"),
            "root_cause_candidates": list(raw_roots[:8]) if isinstance(raw_roots, list) else [],
            "constraint_checks": [c for c in (raw_checks if isinstance(raw_checks, list) else []) if isinstance(c, Mapping) and c.get("verdict") != "passed"][:20],
            "collaboration_findings": list(raw_findings[:12]) if isinstance(raw_findings, list) else [],
            "rerun_plan": report.get("rerun_plan", {}),
        }
        return {
            "run_id": run_id,
            "diagnosis": summary,
            "event_samples": samples[-50:],
        }, valid_refs, seq_to_span
    def _validate_findings(
        self,
        raw: object,
        valid_refs: set[str],
        seq_to_span: Mapping[int, str],
    ) -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]]:
        payload = raw if isinstance(raw, Mapping) else {}
        findings: list[dict[str, object]] = []
        rejected: list[dict[str, object]] = []
        raw_findings = payload.get("findings")
        for item in raw_findings if isinstance(raw_findings, list) else []:
            if not isinstance(item, Mapping):
                rejected.append({"reason": "invalid_finding_shape"}); continue
            mode = str(item.get("mode") or "")
            refs = item.get("evidence_refs")
            refs_list = [str(ref) for ref in refs if str(ref) in valid_refs] if isinstance(refs, (list, tuple)) else []
            sequence = item.get("sequence")
            if isinstance(sequence, (int, float)) and int(sequence) not in seq_to_span:
                rejected.append({"mode": mode, "reason": "unknown_sequence", "sequence": sequence}); continue
            if mode not in self.ALLOWED_MODES:
                rejected.append({"mode": mode, "reason": "mode_not_allowed"}); continue
            if not refs_list:
                rejected.append({"mode": mode, "reason": "missing_or_unknown_evidence_ref"}); continue
            try:
                confidence = max(0.0, min(1.0, float(str(item.get("confidence", 0.5)))))
            except ValueError:
                confidence = 0.5
            rationale = str(item.get("rationale") or "")[:500]
            if self.redactor is not None and hasattr(self.redactor, "redact"):
                rationale = str(self.redactor.redact(rationale))
            findings.append({
                "mode": mode, "category": str(item.get("category") or "semantic")[:40],
                "sequence": int(sequence) if isinstance(sequence, (int, float)) else 0,
                "span_id": str(item.get("span_id") or (seq_to_span.get(int(sequence)) if isinstance(sequence, (int, float)) else "") or ""),
                "confidence": round(confidence, 3), "evidence_refs": refs_list,
                "rationale": rationale, "authoritative": False, "derived": True,
            })
        ranked: list[dict[str, object]] = []
        raw_ranked = payload.get("ranked_root_causes")
        for item in raw_ranked if isinstance(raw_ranked, list) else []:
            if not isinstance(item, Mapping):
                continue
            mode = str(item.get("mode") or "unknown")
            refs = item.get("evidence_refs")
            refs_list = [str(ref) for ref in refs if str(ref) in valid_refs] if isinstance(refs, (list, tuple)) else []
            if not refs_list:
                rejected.append({"mode": mode, "reason": "root_cause_missing_evidence"}); continue
            ranked.append({
                "mode": mode, "sequence": item.get("sequence"), "span_id": str(item.get("span_id") or ""),
                "confidence": item.get("confidence", 0.5), "evidence_refs": refs_list,
                "reason": str(item.get("reason") or "")[:300],
            })
        return findings, ranked, rejected
    def judge_run(
        self,
        run_id: str,
        events: Sequence[Mapping[str, object]],
        *,
        diagnosis: Mapping[str, object] | None = None,
        force: bool = False,
    ) -> dict[str, object]:
        if not self.enabled:
            raise JudgeError("judge 未启用（需显式 opt-in）", code="judge_disabled")
        packet, valid_refs, seq_to_span = self._evidence(run_id, events, diagnosis or {})
        source_digest = self.result_store.digest(packet)
        cache_binding = {"source_digest": source_digest, "provider": self.provider_name,
                         "prompt_version": self.prompt_version}
        cache_key = self.result_store.digest(cache_binding)
        now = time.time()
        if not force:
            cached = self.result_store.get_cached(run_id, cache_key, now=now)
            if cached is not None:
                result = dict(cached); result["cached"] = True
                previous_cache = result.get("cache")
                cache_meta = dict(previous_cache) if isinstance(previous_cache, Mapping) else {}
                cache_meta["hit"] = True
                result["cache"] = cache_meta
                cached_budget = result.get("budget")
                cached_used = int(str(cached_budget.get("used") or 0)) if isinstance(cached_budget, Mapping) else 0
                result["audit"] = self._audit(run_id, cache_key=cache_key, source_digest=source_digest,
                                              outcome="cached", cached=True, budget_used=cached_used)
                return result
        budget = self.result_store.reserve_budget(run_id, now=now)
        budget_used = int(str(budget.get("used") or 0))
        if not budget.get("allowed"):
            self._audit(run_id, cache_key=cache_key, source_digest=source_digest,
                        outcome="budget_exhausted", error_code="judge_budget_exhausted", budget_used=budget_used)
            raise JudgeError(f"judge 预算耗尽: {budget_used}/{self.max_calls_per_run} (hard_cap={self.budget_hard_cap})", code="judge_budget_exhausted")
        try:
            raw = self.provider.judge(packet)
        except Exception as exc:
            self._audit(run_id, cache_key=cache_key, source_digest=source_digest,
                        outcome="provider_error", error_code="judge_provider_error", budget_used=budget_used)
            raise JudgeError(f"judge provider 失败: {type(exc).__name__}: {exc}", code="judge_provider_error") from exc
        findings, ranked, rejected = self._validate_findings(raw, valid_refs, seq_to_span)
        raw_map = raw if isinstance(raw, Mapping) else {}
        raw_constraints = raw_map.get("proposed_constraints")
        proposal_list = [item for item in raw_constraints if isinstance(item, Mapping)] if isinstance(raw_constraints, list) else []
        from .judge_scoring import validate_judge_constraints
        constraint_validation = validate_judge_constraints(proposal_list, events)
        result = {
            "schema": "diagnosis-judge-v1", "run_id": run_id, "provider": self.provider_name,
            "provider_version": self.provider_version, "prompt_version": self.prompt_version,
            "source_digest": source_digest, "cache_binding": cache_binding, "cache_key": cache_key,
            "findings": findings, "ranked_root_causes": ranked, "rejected_findings": rejected,
            "proposed_constraints": constraint_validation["results"],
            "rejected_constraints": constraint_validation["rejected_constraints"],
            "cached": False, "generated_at": now,
            "cache": {"key": cache_key, "binding": cache_binding, "ttl_seconds": self.cache_ttl_seconds, "hit": False},
            "provenance": {"authoritative": False, "derived": True, "lossy": True,
                           "synthesized": True, "provider": self.provider_name,
                           "provider_version": self.provider_version,
                           "prompt_version": self.prompt_version, "source_digest": source_digest,
                           "cache_binding": cache_binding, "non_blocking": True},
            "budget": {"used": budget_used, "max": self.max_calls_per_run,
                       "remaining": int(str(budget.get("remaining") or 0)),
                       "hard_cap": self.budget_hard_cap, "clamped": self.budget_clamped},
            "advisory": {"blocking": False, "can_block_repair": False,
                         "authority_scope": "advisory_only",
                         "deterministic_verdicts_unchanged": True},
            "blocking": False, "can_block_repair": False,
            "authority_scope": "advisory_only", "deterministic_verdicts_unchanged": True,
            "view": {"view_kind": "derived", "schema_version": "diagnosis-judge-v1",
                     "source": "diagnosis_judge", "canonical_source": "observability_events",
                     "derived": True, "lossy": True, "authoritative": False,
                     "non_blocking": True, "truncated": False,
                     "event_cursor": max(seq_to_span, default=0),
                     "event_count": len(events), "filters": {"run_id": run_id}},
        }
        self.result_store.put_cached(run_id, cache_key, result)
        result["audit"] = self._audit(run_id, cache_key=cache_key, source_digest=source_digest,
                                      outcome="ok", budget_used=budget_used)
        return result


class StrictRubricJudgeProvider(RubricJudgeProvider):
    name = "rubric-strict-v1"
    version = "1"
    def judge(self, packet: Mapping[str, object]) -> Mapping[str, object]:
        raw = super().judge(packet); result = dict(raw)
        raw_findings = raw.get("findings"); source = raw_findings if isinstance(raw_findings, list) else []
        result["findings"] = [item for item in source if isinstance(item, Mapping) and float(str(item.get("confidence", 0.5))) >= 0.75]
        return result


def resolve_judge_provider(spec: str) -> JudgeProvider:
    """Resolve a configured built-in provider without arbitrary imports."""
    key = str(spec or DEFAULT_JUDGE_PROVIDER).strip().lower()
    if key in {"rubric", "rubric-v1"}:
        return RubricJudgeProvider()
    if key in {"strict-rubric", "rubric-strict-v1", "strict"}:
        return StrictRubricJudgeProvider()
    raise JudgeError(f"unknown judge provider: {spec}", code="judge_provider_unknown")


def available_judge_providers() -> tuple[str, ...]:
    return ("rubric", "strict-rubric")


def run_parallel_judges(workspace_root: Path, providers: Sequence[JudgeProvider], run_id: str, events: Sequence[Mapping[str, object]], *,
                        diagnosis: Mapping[str, object] | None = None, timeout_seconds: float = 5.0, max_calls_per_run: int = 100) -> dict[str, object]:
    """Run multiple Judge providers concurrently and aggregate consensus."""
    from krelcode.state.session.checkpoint import aggregate_judge_reports
    services = [DiagnosisJudgeService(workspace_root, enabled=True, provider=provider, max_calls_per_run=max_calls_per_run) for provider in providers]
    class _Adapter:
        def __init__(self, service: DiagnosisJudgeService) -> None:
            self.service = service; self.name = service.provider_name
        def judge(self, _payload: Mapping[str, object]) -> Mapping[str, object]:
            return self.service.judge_run(run_id, events, diagnosis=diagnosis)
    parallel: Mapping[str, object] = run_providers_parallel([_Adapter(service) for service in services], {}, timeout_seconds=timeout_seconds, method="judge")
    raw_results = parallel.get("results")
    result_rows = [item for item in raw_results if isinstance(item, Mapping)] if isinstance(raw_results, list) else []
    reports = [dict(item["result"]) for item in result_rows if item.get("succeeded") and isinstance(item.get("result"), Mapping)]
    consensus: dict[str, object] = dict(aggregate_judge_reports(run_id, reports))
    consensus["parallel"] = {"provider_count": parallel.get("provider_count", 0), "succeeded": parallel.get("succeeded", 0),
        "failed": parallel.get("failed", 0), "timed_out": parallel.get("timed_out", 0), "degraded": parallel.get("degraded", False),
        "results": [{key: item.get(key) for key in ("provider", "succeeded", "timed_out", "error", "elapsed_ms")} for item in result_rows]}
    consensus["degraded"] = bool(parallel.get("degraded") or not reports)
    consensus["blocking"] = False
    consensus["can_block_repair"] = False
    consensus["authority_scope"] = "advisory_only"
    consensus["deterministic_verdicts_unchanged"] = True
    advisory = consensus.get("advisory")
    advisory_map = dict(advisory) if isinstance(advisory, Mapping) else {}
    advisory_map.update({"blocking": False, "can_block_repair": False,
                         "authority_scope": "advisory_only",
                         "deterministic_verdicts_unchanged": True})
    consensus["advisory"] = advisory_map
    return consensus
