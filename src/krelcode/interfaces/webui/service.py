"""CLI lifecycle-managed localhost Web UI."""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import math
import secrets
import sys
import threading
import time
import uuid
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence, TypedDict

from .server import DashboardHTTPServer
from .store import DashboardStore
from krelcode.core.layout import WorkspaceLayout
from krelcode.core.redact import SecretRedactor
from krelcode.observability.experiments import (
    _llm_span_checks,
    _retrieval_span_checks,
    _span_overall,
    _tool_span_checks,
)
from krelcode.observability.metrics import SLOThresholds, thresholds_from_mapping
from krelcode.observability.settings import SLOConfig, TokenBudgetConfig
from . import DiagnosisService
from .event_filters import view_metadata
from .failure_bundle import (
    build_decision_chain_report,
    build_failure_context_report,
    build_narrative_report,
    build_tool_chain_report,
)


def _str_tuple(value: object) -> tuple[str, ...]:
    """把 ``[webui].failure_bundle_keys`` 收敛成去重的字符串元组。"""
    if isinstance(value, str):
        items: list[object] = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return ()
    seen: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in seen:
            seen.append(text)
    return tuple(seen)


@dataclass(frozen=True)
class WebUIOptions:
    """Resolve whether the current CLI process hosts the Web UI.

    ``auto`` follows the interactive CLI: if stdin is not a TTY (headless,
    tests, pipes, IDE stream-json), no listener is opened.  ``--webui`` and
    ``[webui].enabled = true`` can force it; ``--no-webui`` disables it.
    """

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8765
    open_browser: bool = False
    port_scan: int = 10
    failure_bundle_keys: tuple[str, ...] = ()
    summary_enabled: bool = False
    summary_max_chars: int = 1200
    summary_max_calls_per_run: int = 5
    summary_cache_ttl_seconds: int = 3600
    slo_thresholds: SLOThresholds = field(default_factory=SLOThresholds)
    slo_config: SLOConfig = field(default_factory=SLOConfig)
    token_budget_config: TokenBudgetConfig = field(
        default_factory=TokenBudgetConfig)

    @classmethod
    def from_args_and_config(
        cls,
        args: argparse.Namespace,
        config: Mapping[str, object],
        *,
        interactive: bool,
    ) -> "WebUIOptions":
        section = config.get("webui")
        raw = section if isinstance(section, Mapping) else {}
        explicit = getattr(args, "webui", None)
        configured = raw.get("enabled", "auto")
        if explicit is not None:
            enabled = bool(explicit)
        elif isinstance(configured, str):
            mode = configured.strip().lower()
            if mode not in {"auto", "on", "off", "true", "false"}:
                mode = "auto"
            enabled = interactive if mode == "auto" else mode in {"on", "true"}
        else:
            # Explicit true is a force-enable, even for headless runs.
            enabled = bool(configured)
        observability = config.get("observability")
        observability_raw = (
            observability if isinstance(observability, Mapping) else {})
        slo = observability_raw.get("slo")
        slo_config = SLOConfig.from_mapping(
            slo if isinstance(slo, Mapping) else {})
        token_budget = observability_raw.get("token_budget")
        token_budget_config = TokenBudgetConfig.from_mapping(
            token_budget if isinstance(token_budget, Mapping) else {})
        summary = raw.get("summary")
        summary_raw = summary if isinstance(summary, Mapping) else {}
        return cls(
            enabled=enabled,
            host=str(raw.get("host") or "127.0.0.1"),
            port=_bounded_int(raw.get("port"), 8765, 0, 65_535),
            open_browser=bool(raw.get("open_browser", False)),
            port_scan=_bounded_int(raw.get("port_scan"), 10, 1, 100),
            failure_bundle_keys=_str_tuple(raw.get("failure_bundle_keys")),
            summary_enabled=bool(summary_raw.get("enabled", False)),
            summary_max_chars=_bounded_int(
                summary_raw.get("max_chars"), 1200, 200, 8_000),
            summary_max_calls_per_run=_bounded_int(
                summary_raw.get("max_calls_per_run"), 5, 1, 100),
            summary_cache_ttl_seconds=_bounded_int(
                summary_raw.get("cache_ttl_seconds"), 3600, 0, 7 * 86400),
            slo_thresholds=slo_config.thresholds,
            slo_config=slo_config,
            token_budget_config=token_budget_config,
        )


class _ServerKwargs(TypedDict, total=False):
    """``DashboardHTTPServer`` 的可选注入项（None/空值不传）。"""

    control: object
    live_status: object
    failure_bundle_keys: tuple[str, ...]
    summary_service: object
    diagnosis_service: object
    span_analysis_service: object


class SummaryError(RuntimeError):
    """Derived summary generation error (visible, non-authoritative)."""

    def __init__(self, message: str, *, code: str = "summary_error") -> None:
        super().__init__(message)
        self.code = code


class SummaryProvider(Protocol):
    name: str

    def summarize(self, context: Mapping[str, object]) -> str: ...


class ExtractiveSummaryProvider:
    """Deterministic offline fallback; never calls a model or network."""

    name = "extractive-v1"

    def summarize(self, context: Mapping[str, object]) -> str:
        failure = context.get("failure")
        failure_map = failure if isinstance(failure, Mapping) else {}
        decisions = context.get("decisions")
        tools = context.get("tools")
        narrative = context.get("narrative")
        decision_rows = decisions if isinstance(decisions, list) else []
        tool_rows = tools if isinstance(tools, list) else []
        narrative_rows = narrative if isinstance(narrative, list) else []
        lines = [
            f"Run {context.get('run_id') or '-'} derived summary (non-authoritative)",
            f"Failure: {(failure_map.get('label') or 'none')}",
            f"Decisions: {len(decision_rows)} · Tools: {len(tool_rows)} · Narrative nodes: {len(narrative_rows)}",
        ]
        for row in decision_rows[:6]:
            if isinstance(row, Mapping):
                lines.append(
                    f"- decision {row.get('kind')}: {row.get('chosen')} "
                    f"({str(row.get('reason') or '')[:80]})")
        for row in tool_rows[:6]:
            if isinstance(row, Mapping):
                lines.append(
                    f"- tool {row.get('tool_name')}: {row.get('status')}"
                    f"{' (side-effect)' if row.get('side_effect_observed') else ''}")
        for row in narrative_rows[:6]:
            if isinstance(row, Mapping):
                lines.append(f"- {row.get('kind')}: {row.get('title')}")
        return "\n".join(lines)


class DerivedSummaryService:
    """Opt-in, cached, budgeted, explicitly non-authoritative summary view."""

    PROMPT_VERSION = "summary-v1"

    def __init__(
        self,
        workspace_root: Path,
        *,
        enabled: bool = True,
        provider: Optional[SummaryProvider] = None,
        max_chars: int = 1200,
        max_calls_per_run: int = 5,
        cache_ttl_seconds: int = 3600,
        redactor: Optional[SecretRedactor] = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).expanduser().resolve()
        self.layout = WorkspaceLayout.for_workspace(self.workspace_root)
        self.enabled = bool(enabled)
        self.provider: SummaryProvider = provider or ExtractiveSummaryProvider()
        self.max_chars = max(200, min(int(max_chars), 8_000))
        self.max_calls_per_run = max(1, min(int(max_calls_per_run), 100))
        self.cache_ttl_seconds = max(0, int(cache_ttl_seconds))
        self.redactor = redactor or SecretRedactor()
        self.cache_root = self.layout.observability / "summaries"
        self.budget_root = self.cache_root / "budget"

    def _safe_key(self, value: str) -> str:
        safe = "".join(ch for ch in str(value or "") if ch.isalnum() or ch in "-_.")
        return safe.strip(".") or "run"

    def _digest(self, value: object) -> str:
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), default=str)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _build_context(
        self, run_id: str, events: Sequence[Mapping[str, object]],
    ) -> dict[str, object]:
        failure = build_failure_context_report(events, run_id=run_id, before=20, after=10)
        decisions = build_decision_chain_report(events, run_id=run_id)
        tools = build_tool_chain_report(events, run_id=run_id)
        narrative = build_narrative_report(events, run_id=run_id, after_sequence=0, limit=80)
        failure_map = failure.get("failure")
        failure_summary: dict[str, object] = {}
        if isinstance(failure_map, Mapping):
            failure_summary = {
                "label": f"{failure_map.get('kind')}/{failure_map.get('name')}" if failure_map.get("name") else "",
                "sequence": failure_map.get("sequence"),
                "failure_count": failure_map.get("failure_count", 0),
            }
        raw_decisions = decisions.get("decisions")
        raw_tools = tools.get("tools")
        raw_narrative = narrative.get("nodes")
        decision_rows = [
            {key: item.get(key) for key in ("kind", "chosen", "reason", "sequence")}
            for item in (raw_decisions if isinstance(raw_decisions, list) else [])
            if isinstance(item, Mapping)
        ][:20]
        tool_rows = [
            {
                "tool_name": item.get("tool_name"),
                "status": item.get("status"),
                "side_effect_observed": bool(item.get("side_effect_observed")),
                "started_sequence": item.get("started_sequence"),
            }
            for item in (raw_tools if isinstance(raw_tools, list) else [])
            if isinstance(item, Mapping)
        ][:20]
        narrative_rows = [
            {key: item.get(key) for key in ("kind", "title", "status", "sequence")}
            for item in (raw_narrative if isinstance(raw_narrative, list) else [])
            if isinstance(item, Mapping)
        ][:30]
        return {
            "run_id": run_id,
            "failure": failure_summary,
            "decisions": decision_rows,
            "tools": tool_rows,
            "narrative": narrative_rows,
        }

    def _cache_path(self, run_key: str, digest: str) -> Path:
        return self.cache_root / run_key / f"{digest}.json"

    def _budget_path(self, run_key: str) -> Path:
        return self.budget_root / f"{run_key}.json"

    def _read_budget(self, run_key: str) -> list[float]:
        path = self._budget_path(run_key)
        if not path.is_file():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        calls = raw.get("calls") if isinstance(raw, Mapping) else None
        return [float(item) for item in calls if isinstance(item, (int, float))] if isinstance(calls, list) else []

    def _write_budget(self, run_key: str, calls: list[float]) -> None:
        self.budget_root.mkdir(parents=True, exist_ok=True)
        path = self._budget_path(run_key)
        tmp = path.with_name(path.name + f".tmp-{uuid.uuid4().hex[:6]}")
        tmp.write_text(json.dumps({"calls": calls[-100:]}, ensure_ascii=False), encoding="utf-8")
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        tmp.replace(path)

    def summarize_run(
        self,
        run_id: str,
        events: Sequence[Mapping[str, object]],
        *,
        force: bool = False,
    ) -> dict[str, object]:
        if not self.enabled:
            raise SummaryError("summary 未启用（[webui].summary.enabled=false）",
                               code="summary_disabled")
        run_key = self._safe_key(run_id)
        context = self._build_context(run_id, events)
        context_digest = self._digest(context)
        cache_key = self._digest({
            "context": context_digest, "provider": self.provider.name,
            "prompt": self.PROMPT_VERSION, "max_chars": self.max_chars,
        })
        cache_path = self._cache_path(run_key, cache_key)
        now = time.time()
        if not force and cache_path.is_file():
            try:
                raw = json.loads(cache_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raw = None
            if isinstance(raw, Mapping):
                generated_at = float(str(raw.get("generated_at") or 0.0))
                fresh = (
                    self.cache_ttl_seconds <= 0
                    or not generated_at
                    or now - generated_at <= self.cache_ttl_seconds)
                if fresh and str(raw.get("summary") or "").strip():
                    cached_payload = dict(raw)
                    cached_payload["cached"] = True
                    cached_payload["view"] = view_metadata(
                        view_kind="derived", schema_version="derived-summary-v1",
                        source="derived_summary_cache",
                        event_count=len(events), truncated=True, derived=True,
                        lossy=True, canonical_source="observability_events",
                        filters={"run_id": run_id, "force": False})
                    return cached_payload
        calls = self._read_budget(run_key)
        if len(calls) >= self.max_calls_per_run:
            raise SummaryError(
                f"summary 预算耗尽: {len(calls)}/{self.max_calls_per_run}",
                code="summary_budget_exhausted")
        calls.append(now)
        self._write_budget(run_key, calls)
        try:
            summary = str(self.provider.summarize(context) or "").strip()
        except Exception as exc:
            raise SummaryError(f"summary provider 失败: {type(exc).__name__}: {exc}",
                               code="summary_provider_error") from exc
        summary = self.redactor.redact(summary)
        if len(summary) > self.max_chars:
            summary = summary[: self.max_chars - 1] + "…"
        if not summary:
            raise SummaryError("summary provider 返回空内容", code="summary_empty")
        summary_payload: dict[str, object] = {
            "schema": "derived-summary-v1",
            "run_id": run_id,
            "summary": summary,
            "cached": False,
            "provider": self.provider.name,
            "prompt_version": self.PROMPT_VERSION,
            "source_digest": context_digest,
            "generated_at": now,
            "provenance": {
                "authoritative": False, "derived": True, "lossy": True,
                "synthesized": True, "provider": self.provider.name,
                "prompt_version": self.PROMPT_VERSION,
                "source": "observability_events",
                "source_digest": context_digest,
            },
            "budget": {
                "used": len(calls), "max": self.max_calls_per_run,
                "remaining": max(0, self.max_calls_per_run - len(calls)),
            },
            "input_chars": len(json.dumps(context, ensure_ascii=False, default=str)),
            "truncated": len(summary) >= self.max_chars,
        }
        summary_payload["view"] = view_metadata(
            view_kind="derived", schema_version="derived-summary-v1",
            source="derived_summary", event_count=len(events),
            truncated=bool(summary_payload["truncated"]), derived=True, lossy=True,
            canonical_source="observability_events",
            filters={"run_id": run_id, "force": bool(force)})
        self.cache_root.mkdir(parents=True, exist_ok=True)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_name(cache_path.name + f".tmp-{uuid.uuid4().hex[:6]}")
        tmp.write_text(json.dumps(summary_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        tmp.replace(cache_path)
        return summary_payload


class WebUIService:
    """Host the Web frontend inside one CLI process.

    The HTTP server runs on a daemon thread and reads the shared observability
    journal.  A bind failure is reported and ignored; the terminal Agent must
    remain usable even when the Web UI cannot start.
    """

    def __init__(
        self,
        workspace_root: Path,
        options: WebUIOptions,
        *,
        note: Optional[Callable[[str], None]] = None,
        token: Optional[str] = None,
        store: Optional[DashboardStore] = None,
        audit_path: Optional[Path] = None,
        audit_reader: object | None = None,
        tool_control: object | None = None,
        live_status: object | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).expanduser().resolve()
        self.options = options
        self.note = note or (lambda message: print(message, file=sys.stderr))
        self.token = token or secrets.token_urlsafe(32)
        self.store = store or DashboardStore(
            self.workspace_root,
            slo_thresholds=self.options.slo_thresholds,
            slo_config=self.options.slo_config,
            token_budget_config=self.options.token_budget_config,
            audit_path=audit_path,
            audit_reader=audit_reader,  # type: ignore[arg-type]
        )
        self.tool_control = tool_control
        self.live_status = live_status
        self.diagnosis_service = DiagnosisService(self.workspace_root)
        self.span_analysis_service = SpanAnalysisService(self.workspace_root)
        self.summary_service = (
            DerivedSummaryService(
                self.workspace_root,
                enabled=self.options.summary_enabled,
                max_chars=self.options.summary_max_chars,
                max_calls_per_run=self.options.summary_max_calls_per_run,
                cache_ttl_seconds=self.options.summary_cache_ttl_seconds,
            ) if self.options.summary_enabled else None)
        self._server: Optional[DashboardHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._url = ""

    @property
    def url(self) -> str:
        return self._url

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        if self.running:
            return True
        try:
            host = _loopback_host(self.options.host)
        except ValueError as exc:
            self.note(f"[webui] {exc}")
            return False
        ports = self._candidate_ports()
        # 可选项只在有值时传：既有测试替身只接受 (address, store, token)。
        kwargs: _ServerKwargs = {}
        if self.tool_control is not None:
            kwargs["control"] = self.tool_control
        if self.live_status is not None:
            kwargs["live_status"] = self.live_status
        if self.options.failure_bundle_keys:
            kwargs["failure_bundle_keys"] = self.options.failure_bundle_keys
        if self.summary_service is not None:
            kwargs["summary_service"] = self.summary_service
        kwargs["diagnosis_service"] = self.diagnosis_service
        kwargs["span_analysis_service"] = self.span_analysis_service
        last_error = ""
        for port in ports:
            try:
                server = DashboardHTTPServer(
                    (host, port), self.store, self.token, **kwargs)
            except OSError as exc:
                last_error = str(exc)
                continue
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.5},
                name="krelcode-webui",
                daemon=True,
            )
            thread.start()
            self._server = server
            self._thread = thread
            actual_host = str(server.server_address[0])
            actual_port = int(server.server_address[1])
            display_host = f"[{actual_host}]" if ":" in actual_host else actual_host
            self._url = f"http://{display_host}:{actual_port}/?token={self.token}"
            if self.options.open_browser:
                webbrowser.open(self._url)
            return True
        suffix = f": {last_error}" if last_error else ""
        self.note(f"[webui] 无法启动本地服务，CLI 继续运行{suffix}")
        return False

    def close(self) -> None:
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def _candidate_ports(self) -> tuple[int, ...]:
        if self.options.port == 0:
            return (0,)
        last = min(65_535, self.options.port + self.options.port_scan - 1)
        return tuple(range(self.options.port, last + 1))


def _loopback_host(host: str) -> str:
    normalized = str(host or "").strip().lower()
    if normalized == "localhost":
        return "127.0.0.1"
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError as exc:
        raise ValueError("Web UI 只允许绑定 loopback 地址") from exc
    if not address.is_loopback:
        raise ValueError("Web UI 只允许绑定 loopback 地址")
    return str(address)


def _bounded_int(value: object, default: int, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, min(parsed, maximum))


__all__ = ["WebUIOptions", "WebUIService"]



def build_span_analysis_report(
    events: Sequence[Mapping[str, object]], *, run_id: str = "",
) -> dict[str, object]:
    """Analyze LLM, tool and retrieval spans with explicit coverage/unknowns."""
    ordered = sorted(
        (dict(event) for event in events),
        key=lambda item: int(str(item.get("sequence") or 0) or 0))
    groups: dict[tuple[str, str], list[dict[str, object]]] = {}
    for event in ordered:
        name = str(event.get("name") or "")
        payload = event.get("payload")
        payload_map = payload if isinstance(payload, Mapping) else {}
        if name in {"llm_attempt_completed", "llm_response_received"}:
            key = ("LLM", str(event.get("span_id") or event.get("event_id") or "llm"))
        elif name in {"tool_call_started", "tool_call_completed"}:
            call = payload_map.get("tool_call")
            call_map = call if isinstance(call, Mapping) else {}
            key = ("TOOL", str(call_map.get("id") or event.get("span_id") or event.get("event_id") or "tool"))
        elif name == "knowledge_loaded":
            key = ("RETRIEVAL", str(event.get("span_id") or event.get("event_id") or "retrieval"))
        else:
            continue
        groups.setdefault(key, []).append(event)
    spans: list[dict[str, object]] = []
    for (group_kind, group_key), group in groups.items():
        span_name = ""
        if group_kind == "LLM":
            checks = _llm_span_checks(group)
            model_name = ""
            for item in group:
                item_payload = item.get("payload")
                if isinstance(item_payload, Mapping) and item_payload.get("model"):
                    model_name = str(item_payload.get("model")); break
            span_name = ("chat " + model_name).strip()
        elif group_kind == "TOOL":
            checks = _tool_span_checks(group)
            start = next((item for item in group if item.get("name") == "tool_call_started"), group[0])
            start_payload = start.get("payload")
            payload = start_payload if isinstance(start_payload, Mapping) else {}
            raw_call = payload.get("tool_call")
            call = raw_call if isinstance(raw_call, Mapping) else {}
            span_name = str(call.get("name") or "tool")
        else:
            checks = _retrieval_span_checks(group)
            span_name = "retrieval.knowledge"
        verdict, coverage = _span_overall(checks)
        flags = [
            f"{check}:{data.get('verdict')}"
            for check, data in checks.items()
            if data.get("verdict") in {"warn", "fail", "unknown"}
        ]
        status = "error" if verdict == "fail" else "ok"
        evidence = [f"seq:{item.get('sequence')}" for item in group]
        spans.append({
            "span_id": str(group[0].get("span_id") or group_key),
            "kind": group_kind, "name": span_name.strip(), "status": status,
            "verdict": verdict, "coverage": coverage,
            "checks": checks, "flags": flags, "evidence": evidence,
        })
    summary: dict[str, dict[str, int]] = {}
    for kind in ("LLM", "TOOL", "RETRIEVAL"):
        rows = [item for item in spans if item["kind"] == kind]
        summary[kind] = {
            "total": len(rows),
            **{v: sum(1 for item in rows if item["verdict"] == v)
               for v in ("pass", "warn", "fail", "unknown")},
        }
    return {
        "schema": "span-analysis-v1",
        "analysis_level": "span",
        "run_id": run_id,
        "event_count": len(ordered),
        "spans": spans,
        "summary": summary,
        "view": view_metadata(
            view_kind="derived", schema_version="span-analysis-v1",
            source="observability_events", event_count=len(ordered),
            event_cursor=int(str(ordered[-1].get("sequence") or 0)) if ordered else 0,
            derived=True, lossy=True,
            canonical_source="observability_events",
            filters={"run_id": run_id}),
    }


class SpanAnalysisService:
    """Run span- and trace-level diagnostic projections."""

    def __init__(self, workspace_root: Path) -> None:
        self.workspace_root = Path(workspace_root).expanduser().resolve()

    def analyze_run(
        self, run_id: str, events: Sequence[Mapping[str, object]],
    ) -> dict[str, object]:
        return build_span_analysis_report(events, run_id=run_id)

    def analyze_trace(
        self, run_id: str, events: Sequence[Mapping[str, object]],
        *, expected_path: Sequence[str] | None = None,
    ) -> dict[str, object]:
        return build_trace_analysis_report(events, run_id=run_id, expected_path=expected_path)


def _tr_check(verdict: str, coverage: str, evidence: Sequence[str], detail: str = "", **metrics: object) -> dict[str, object]:
    return {"verdict": verdict, "coverage": coverage, "evidence": list(evidence)[:20], "detail": detail[:300], **metrics}


def _tr_payload(event: Mapping[str, object]) -> Mapping[str, Any]:
    raw = event.get("payload")
    return raw if isinstance(raw, Mapping) else {}


def _tr_map(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _tr_token(name: str) -> str:
    if name in {"run_started", "run_finished", "run_failed", "run_cancelled"}: return name if name == "run_started" else "finish"
    if name.startswith("llm_"): return "model"
    if name.startswith("tool_call_"): return "tool"
    if name in {"approval_requested", "approval_resolved", "security_decision_recorded", "permission_denied"}: return "approval"
    if name == "knowledge_loaded": return "retrieval"
    if name.startswith("memory_"): return "memory"
    if name.startswith("context_") or name.startswith("compact"): return "context"
    return ""


def build_trace_analysis_report(events: Sequence[Mapping[str, object]], *, run_id: str = "", expected_path: Sequence[str] | None = None) -> dict[str, object]:
    """Analyze path conformance, retry/loop/backtracking and data passing."""
    ordered: list[Mapping[str, Any]] = sorted(events, key=lambda e: int(str(e.get("sequence") or 0) or 0))
    names = [str(e.get("name") or "") for e in ordered]
    ev = [f"seq:{e.get('sequence')}" for e in ordered]
    starts = [i for i, n in enumerate(names) if n == "run_started"]
    terminals = [i for i, n in enumerate(names) if n in {"run_finished", "run_failed", "run_cancelled"}]
    violations: list[str] = []
    if not starts: violations.append("missing_run_started")
    elif starts[0] != 0 and any(names[i] in {"llm_response_received", "llm_attempt_completed", "tool_call_started"} for i in range(starts[0])):
        violations.append("activity_before_run_started")
    if not terminals: violations.append("missing_terminal_event")
    elif terminals[0] != len(names) - 1: violations.append("events_after_terminal")
    tokens = [_tr_token(n) for n in names]
    actual_path = list(dict.fromkeys([t for t in tokens if t]))
    expected = [str(t) for t in (expected_path or []) if str(t).strip()]
    missing: list[str] = []; out_of_order: list[str] = []
    if expected:
        pos = -1
        for token in expected:
            matches = [i for i, t in enumerate(tokens) if t == token and i > pos]
            if matches: pos = matches[0]
            elif token in actual_path: out_of_order.append(token)
            else: missing.append(token)
    path_verdict = "fail" if (violations or missing or out_of_order) else ("unknown" if not terminals or len(ordered) < 2 else "pass")
    path_check = _tr_check(path_verdict, "full" if expected else "partial", ev, ";".join(violations + [f"missing:{m}" for m in missing] + [f"order:{o}" for o in out_of_order]), expected_path=expected, actual_path=actual_path)
    # Retry / backtracking / loop
    steps = [int(str(_tr_payload(e).get("step"))) for e in ordered
             if str(e.get("name") or "") == "step_started" and isinstance(_tr_payload(e).get("step"), (int, float))]
    backtracks = [steps[i] for i in range(1, len(steps)) if steps[i] < steps[i - 1]]
    replans = sum(1 for e in ordered if str(e.get("name") or "") == "recovery_decided"
                  and str(_tr_payload(e).get("strategy") or "") == "replan")
    attempts: dict[str, int] = {}; retry_events: list[str] = []
    for e in ordered:
        if str(e.get("name") or "") != "llm_attempt_completed": continue
        payload = _tr_payload(e)
        cid = str(payload.get("call_id") or payload.get("attempt_id") or "llm")
        idx = int(str(payload.get("attempt_index") or 0) or 0)
        attempts[cid] = max(attempts.get(cid, 0), idx)
        if idx > 0: retry_events.append(f"seq:{e.get('sequence')}")
    max_attempt = max(attempts.values(), default=0)
    retry_check = _tr_check("unknown", "missing", [], "no llm attempt metadata") if not attempts else _tr_check(
        "fail" if max_attempt > 10 else "warn" if max_attempt >= 2 else "pass", "full", retry_events,
        "retry limit exceeded" if max_attempt > 10 else "high retry count" if max_attempt >= 2 else "retries within bounds", max_attempt_index=max_attempt)
    step_check = _tr_check("unknown", "missing", [], "step markers not recorded") if not steps else _tr_check(
        "fail" if len(backtracks) > 1 else "warn" if backtracks else "pass", "full", ev,
        f"step regression: {backtracks[:5]}" if backtracks else "steps monotonic", step_count=len(steps))
    loop_counts: dict[str, int] = {}; sig_events: dict[str, list[str]] = {}
    for e in ordered:
        if str(e.get("name") or "") != "tool_call_started": continue
        payload = _tr_payload(e)
        call = payload.get("tool_call"); call_map = call if isinstance(call, Mapping) else {}
        tname = str(call_map.get("name") or "")
        if not tname: continue
        key = tname + ":" + hashlib.sha256(json.dumps(call_map.get("arguments") or {}, sort_keys=True, default=str).encode()).hexdigest()[:16]
        loop_counts[key] = loop_counts.get(key, 0) + 1; sig_events.setdefault(key, []).append(f"seq:{e.get('sequence')}")
    max_loop = max(loop_counts.values(), default=0)
    loop_check = _tr_check("unknown", "missing", [], "no tool calls") if not loop_counts else _tr_check(
        "fail" if max_loop >= 3 else "warn" if max_loop == 2 else "pass", "full",
        [s for k, v in loop_counts.items() if v >= 2 for s in sig_events[k]],
        f"repeated tool signature x{max_loop}" if max_loop >= 2 else "no repeated tool signatures", max_repeat=max_loop)
    replay_check = _tr_check("fail" if replans > 5 else "warn" if replans >= 2 else "pass" if replans or steps else "unknown",
                             "partial" if replans else "full", ev, f"replan_count={replans}", replan_count=replans)
    # Data passing
    requested: dict[str, str] = {}; started: dict[str, str] = {}; start_args: dict[str, str] = {}
    data_errors: list[str] = []; data_warnings: list[str] = []; data_events: list[str] = []; requested_order: list[str] = []
    for e in ordered:
        n = str(e.get("name") or ""); payload = _tr_payload(e)
        if n == "llm_response_received":
            msg = _tr_map(payload.get("message"))
            raw_calls = msg.get("tool_calls")
            for call in raw_calls if isinstance(raw_calls, list) else []:
                if isinstance(call, Mapping) and call.get("id"):
                    cid = str(call.get("id")); requested[cid] = str(call.get("name") or ""); requested_order.append(cid); data_events.append(f"seq:{e.get('sequence')}")
        elif n == "tool_call_started":
            call = _tr_map(payload.get("tool_call"))
            cid = str(call.get("id") or ""); tname = str(call.get("name") or "")
            if cid:
                started[cid] = tname; start_args[cid] = hashlib.sha256(json.dumps(call.get("arguments") or {}, sort_keys=True, default=str).encode()).hexdigest()
                if cid in requested and requested[cid] and tname and requested[cid] != tname: data_errors.append(f"name_mismatch:{cid}")
                elif requested and cid not in requested: data_warnings.append(f"unexpected_tool_call:{cid}")
        elif n == "tool_call_completed":
            call = _tr_map(payload.get("tool_call"))
            cid = str(call.get("id") or "")
            if cid not in started: data_errors.append(f"orphan_tool_result:{cid}")
            if cid in started and isinstance(call.get("arguments"), Mapping):
                if hashlib.sha256(json.dumps(call.get("arguments"), sort_keys=True, default=str).encode()).hexdigest() != start_args.get(cid): data_errors.append(f"arguments_mismatch:{cid}")
        elif n in {"approval_requested", "approval_resolved", "security_decision_recorded"}:
            ref = str(payload.get("tool_call_id") or "")
            if ref and ref not in started and ref not in requested: data_errors.append(f"dangling_tool_ref:{ref}")
        elif n == "subagent_spawned":
            required = payload.get("required_facts"); provided = payload.get("facts") or payload.get("handoff_facts")
            if isinstance(required, (list, tuple)) and isinstance(provided, (list, tuple)):
                missing_facts = [str(x) for x in required if str(x) not in {str(y) for y in provided}]
                if missing_facts: data_errors.append("handoff_missing:" + ",".join(missing_facts[:5]))
    completed_ids: set[str] = set(); next_model_found: dict[str, bool] = {}
    for e in ordered:
        n = str(e.get("name") or ""); payload = _tr_payload(e)
        if n == "tool_call_completed":
            call = _tr_map(payload.get("tool_call"))
            cid = str(call.get("id") or ""); completed_ids.add(cid); next_model_found[cid] = False
        elif n in {"llm_response_received", "llm_attempt_completed"}:
            for cid in completed_ids: next_model_found[cid] = True
    for cid in requested_order:
        if cid not in started: data_errors.append(f"missing_tool_call:{cid}")
        elif cid not in completed_ids: data_errors.append(f"missing_tool_result:{cid}")
        elif not next_model_found.get(cid, False) and terminals: data_errors.append(f"tool_result_not_consumed:{cid}")
    data_verdict = "fail" if data_errors else "unknown" if not requested and not started and not data_events else "warn" if data_warnings else "pass"
    data_check = _tr_check(data_verdict, "full" if (requested or started) else "missing", data_events[:20], ";".join(data_errors + data_warnings), error_count=len(data_errors), warning_count=len(data_warnings))
    checks = {"path_conformance": path_check, "step_monotonicity": step_check, "retry_bounds": retry_check,
              "loop_detection": loop_check, "backtracking": replay_check, "data_passing": data_check}
    verdict, coverage = _span_overall(checks)
    return {
        "schema": "trace-analysis-v1", "analysis_level": "trace", "run_id": run_id,
        "event_count": len(ordered), "actual_path": actual_path, "expected_path": expected,
        "checks": checks, "flags": [f"{k}:{v.get('verdict')}" for k, v in checks.items() if v.get("verdict") in {"warn", "fail", "unknown"}],
        "verdict": verdict, "coverage": coverage,
        "view": view_metadata(view_kind="derived", schema_version="trace-analysis-v1", source="observability_events",
                              event_count=len(ordered), event_cursor=int(str(ordered[-1].get("sequence") or 0)) if ordered else 0,
                              derived=True, lossy=True, canonical_source="observability_events", filters={"run_id": run_id, "expected_path": expected}),
    }
