"""Localhost HTTP/SSE frontend hosted by the CLI lifecycle.

The Web UI remains a separate presentation adapter.  It consumes the shared
observability journal and experiment profile format; it never imports
AgentLoop, mutates a running turn, or affects permission/sandbox policy.
"""

from __future__ import annotations

import hmac
import json
import time
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, cast

from .event_filters import filter_events as _filter_events
from . import DiagnosisService
from .failure_bundle import (
    build_decision_chain_report, build_failure_bundle,
    build_failure_context_report, build_narrative_report, build_tool_chain_report,
)
from .event_filters import group_traces as _group_traces
from .event_filters import trace_tree as _trace_tree
from .event_filters import time_travel_fork, time_travel_replay, time_travel_report, time_travel_workspace_preview, time_travel_workspace_restore
from urllib.parse import parse_qs, urlsplit

from krelcode.observability.experiments import (
    ExperimentError,
    KNOBS,
    empty_profile,
    load_profile,
    profile_from_mapping,
    profile_warnings,
    save_profile,
)
from krelcode.observability.models import SCHEMA_VERSION

from .store import DashboardStore, safe_run_id

COOKIE_NAME = "krelcode_observe"
MAX_BODY_BYTES = 1024 * 1024
STATIC_ROOT = Path(__file__).with_name("static")

class DashboardHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: DashboardStore,
        token: str,
        *,
        control: object | None = None,
        live_status: object | None = None,
        failure_bundle_keys: Sequence[str] = (),
        summary_service: object | None = None,
        diagnosis_service: object | None = None,
        span_analysis_service: object | None = None,
    ) -> None:
        self.store = store
        self.token = token
        self.control = control
        self.live_status = live_status
        self.failure_bundle_keys = tuple(failure_bundle_keys)
        self.summary_service = summary_service
        self.diagnosis_service = diagnosis_service
        self.span_analysis_service = span_analysis_service
        super().__init__(server_address, DashboardHandler)

    def handle_error(
        self,
        request: object,
        client_address: tuple[str, int],
    ) -> None:
        """Keep Web client failures out of the CLI's terminal renderer.

        ``ThreadingHTTPServer`` writes uncaught request exceptions, including
        normal browser disconnects, directly to stderr.  The Web UI shares that
        terminal with the interactive prompt, so writing the traceback corrupts
        cursor tracking and leaves panel content inside assistant output.
        """
        del request, client_address

class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "KrelcodeWeb/1"
    sys_version = ""

    @property
    def dashboard(self) -> DashboardHTTPServer:
        return cast(DashboardHTTPServer, self.server)
    def _live(self) -> dict[str, object]:
        """CLI 进程的实时状态（无投影器时返回空 dict）。"""
        provider = self.dashboard.live_status
        if not callable(provider):
            return {}
        try:
            snapshot = provider()
        except Exception:
            return {}
        if not isinstance(snapshot, Mapping):
            return {}
        return {str(key): value for key, value in snapshot.items()}

    def _merged_run(self, run_id: str) -> dict[str, object]:
        """磁盘事实 + 实时状态：同一次 run 时以内存为准（CLI 才是真相）。"""
        payload = self.dashboard.store.get_run(run_id)
        live = self._live()
        if live and str(live.get("run_id", "")) == run_id:
            raw_metrics = payload.get("metrics")
            metrics: dict[str, object] = (
                {str(key): value for key, value in raw_metrics.items()}
                if isinstance(raw_metrics, Mapping) else {})
            metrics.update({
                "status": live.get("status", metrics.get("status")),
                "live": True,
                "has_events": bool(metrics.get("has_events")) or bool(
                    live.get("events")),
                "event_count": max(
                    _as_int(metrics.get("event_count")),
                    _as_int(live.get("events"))),
                "tool_calls": metrics.get("tool_calls", 0),
                "total_tokens": max(
                    _as_int(metrics.get("total_tokens")),
                    _as_int(live.get("total_tokens"))),
                "live_messages": live.get("messages", 0),
                "live_phase": live.get("phase", ""),
                "live_updated_at": live.get("updated_at", 0),
            })
            payload = {**payload, "metrics": metrics, "live": live}
        return payload
    def _control_for(self, query: Mapping[str, list[str]]) -> object | None:
        del query
        return self.dashboard.control
    def do_GET(self) -> None:
        self._dispatch_get()
    def do_PUT(self) -> None:
        self._dispatch_put()
    def do_POST(self) -> None:
        self._dispatch_post()
    def do_OPTIONS(self) -> None:
        self.send_error(HTTPStatus.METHOD_NOT_ALLOWED)
    def log_message(self, format: str, *args: object) -> None:
        # Keep normal operation quiet; startup and explicit errors are enough.
        return
    def _dispatch_get(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query, keep_blank_values=True)
        if path == "/" and self._query_token_valid(query):
            # 用 URL 里的 token 换 cookie，并**直接返回页面**：
            # 以前这里 303 到 "/"，而 "/" 又会因为 cookie 合法再 303，
            # 浏览器拒绝 cookie 时还会落到 401 —— 两种都是"打不开页面"。
            self._serve_static("index.html", set_cookie=True)
            return
        if not self._authorized(query):
            self._send_json({"error": "unauthorized"}, HTTPStatus.UNAUTHORIZED); return
        if path == "/":
            self._serve_static("index.html")
            return
        if path in {"/app.js", "/style.css"}:
            self._serve_static(path.lstrip("/"))
            return
        try:
            if path == "/api/v1/status":
                self._send_json({
                    "ok": True,
                    "schema_version": SCHEMA_VERSION,
                    "workspace": str(self.dashboard.store.workspace_root),
                    "server_time": time.time(),
                })
                return
            if path == "/api/v1/runs":
                limit = _query_int(query, "limit", 200, 1, 1_000)
                live = self._live()
                runs = self.dashboard.store.list_runs(limit=limit)
                if live:
                    live_run_id = str(live.get("run_id", ""))
                    for run in runs:
                        if live_run_id and run.get("run_id") == live_run_id:
                            run["live"] = True
                            run["live_status"] = live.get("status", "")
                self._send_json({"runs": runs, "live": live}); return
            if path == "/api/v1/releases/diff":
                left = _query_string(query, "left")
                right = _query_string(query, "right")
                if not left or not right:
                    raise ValueError(
                        "releases/diff 需要 left 和 right run id")
                self._send_json(
                    self.dashboard.store.diff_runtime_releases(left, right))
                return
            parts = [part for part in path.split("/") if part]
            if len(parts) == 4 and parts[:3] == ["api", "v1", "runs"]:
                self._send_json(self._merged_run(parts[3])); return
            if len(parts) == 5 and parts[:3] == ["api", "v1", "runs"] and parts[4] == "events":
                events = _filter_events(self.dashboard.store.read_events(
                    parts[3], after=_query_int(query, "after", 0, 0, 2_000_000_000),
                    limit=_query_int(query, "limit", 10_000, 1, 50_000)), query)
                if _query_string(query, "format") == "jsonl":
                    body = "".join(json.dumps(item, ensure_ascii=False, default=str) + "\n" for item in events).encode("utf-8")
                    self._send_download(body, _export_name(parts[3], "", "events"), content_type="application/x-ndjson")
                    return
                self._send_json({"events": events}); return
            if len(parts) == 5 and parts[:3] == ["api", "v1", "runs"] and parts[4] == "trace-tree":
                # run → trace → turn → step → span 的树；payload 不复制，只给索引
                events = _filter_events(
                    self.dashboard.store.read_events(
                        parts[3], after=0, limit=50_000), query)
                traces = _trace_tree(events)
                if _query_string(query, "format") == "json":
                    trace_id = _query_string(query, "trace") or "all"
                    body = json.dumps(
                        {
                            "schema_version": SCHEMA_VERSION,
                            "run_id": parts[3],
                            "trace": trace_id,
                            "exported_at": time.time(),
                            "traces": traces,
                        },
                        ensure_ascii=False, indent=2, default=str).encode("utf-8")
                    self._send_download(
                        body, _export_name(parts[3], trace_id, "trace"))
                    return
                self._send_json({"traces": traces}); return
            if len(parts) == 5 and parts[:3] == ["api", "v1", "runs"] and parts[4] == "failure-bundle":
                all_events = self.dashboard.store.read_events(parts[3], after=0, limit=50_000)
                manifest = self.dashboard.store.get_run(parts[3]).get("manifest")
                bundle = build_failure_bundle(
                    run_id=parts[3], events=all_events,
                    manifest=({str(k): v for k, v in manifest.items()} if isinstance(manifest, Mapping) else None),
                    metrics=self.dashboard.store.metrics(parts[3]), extra_keys=self.dashboard.failure_bundle_keys)
                body = json.dumps(bundle, ensure_ascii=False, indent=2, default=str).encode("utf-8")
                self._send_download(body, _export_name(parts[3], "", "failure-bundle"))
                return
            if len(parts) == 5 and parts[:3] == ["api", "v1", "runs"] and parts[4] in {"failure-context", "tool-chain", "decision-chain", "narrative", "failure-diagnosis", "span-analysis", "trace-analysis"}:
                events = self.dashboard.store.read_events(parts[3], after=0, limit=50_000)
                if parts[4] == "failure-context":
                    payload = build_failure_context_report(events, run_id=parts[3], before=_query_int(query, "before", 40, 0, 500), after=_query_int(query, "after", 20, 0, 500))
                elif parts[4] == "tool-chain":
                    payload = build_tool_chain_report(events, run_id=parts[3])
                elif parts[4] == "narrative":
                    payload = build_narrative_report(
                        events, run_id=parts[3],
                        after_sequence=_query_int(query, "after_sequence", 0, 0, 2_000_000_000),
                        limit=_query_int(query, "limit", 200, 1, 2_000))
                elif parts[4] == "span-analysis":
                    service = self.dashboard.span_analysis_service
                    payload = getattr(service, "analyze_run")(parts[3], events) if service is not None else {"error": "span_analysis_unavailable"}
                elif parts[4] == "trace-analysis":
                    raw_path = _query_string(query, "expected_path")
                    tokens = tuple(item.strip() for item in raw_path.split(",") if item.strip()) if raw_path else None
                    service = self.dashboard.span_analysis_service
                    payload = getattr(service, "analyze_trace")(parts[3], events, expected_path=tokens) if service is not None else {"error": "trace_analysis_unavailable"}
                elif parts[4] == "failure-diagnosis":
                    run_payload = self.dashboard.store.get_run(parts[3])
                    contract = run_payload.get("agent_contract")
                    service = self.dashboard.diagnosis_service or DiagnosisService(self.dashboard.store.workspace_root)
                    if _query_string(query, "scope") == "session":
                        manifest = run_payload.get("manifest")
                        session_id = str(manifest.get("session_id") or "") if isinstance(manifest, Mapping) else ""
                        payload = getattr(service, "diagnose_session")(session_id)
                    else:
                        payload = getattr(service, "diagnose_run")(parts[3], events, contract=contract if isinstance(contract, Mapping) else None)
                else:
                    payload = build_decision_chain_report(events, run_id=parts[3])
                self._send_json(payload); return
            if len(parts) == 5 and parts[:3] == ["api", "v1", "runs"] and parts[4] == "traces":
                events = _filter_events(self.dashboard.store.read_events(parts[3], after=0, limit=50_000), query)
                self._send_json({"traces": _group_traces(events)}); return
            if len(parts) == 5 and parts[:3] == ["api", "v1", "runs"] and parts[4] == "trace":
                self._send_json(self.dashboard.store.semantic_trace(parts[3])); return
            if len(parts) == 5 and parts[:3] == ["api", "v1", "runs"] and parts[4] == "span-health":
                self._send_json(self.dashboard.store.span_health(parts[3])); return
            if len(parts) == 5 and parts[:3] == ["api", "v1", "runs"] and parts[4] == "time-travel":
                raw_seq = _query_string(query, "sequence")
                snapshot_id = _query_string(query, "workspace_snapshot")
                try:
                    if snapshot_id:
                        self._send_json(time_travel_workspace_preview(
                            self.dashboard.store.workspace_root,
                            snapshot_id=snapshot_id,
                            include_diff=_query_string(query, "preview") != "0"))
                    else:
                        seq = int(raw_seq) if raw_seq else None
                        self._send_json(time_travel_report(
                            self.dashboard.store.workspace_root,
                            run_id=parts[3], sequence=seq))
                except (TypeError, ValueError) as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST); return
            if len(parts) == 5 and parts[:3] == ["api", "v1", "runs"] and parts[4] == "health":
                self._send_json(self.dashboard.store.execution_health(parts[3])); return
            if len(parts) == 5 and parts[:3] == ["api", "v1", "runs"] and parts[4] == "diagnosis":
                self._send_json(self.dashboard.store.tool_execution_diagnosis(parts[3])); return
            if len(parts) == 5 and parts[:3] == ["api", "v1", "runs"] and parts[4] == "application":
                self._send_json(self.dashboard.store.application(parts[3]).to_dict()); return
            if len(parts) == 5 and parts[:3] == ["api", "v1", "runs"] and parts[4] == "channel":
                self._send_json(self.dashboard.store.channel(parts[3])); return
            if len(parts) == 5 and parts[:3] == ["api", "v1", "runs"] and parts[4] == "release":
                self._send_json(self.dashboard.store.runtime_release(parts[3]).to_dict()); return
            if len(parts) == 5 and parts[:3] == ["api", "v1", "runs"] and parts[4] == "stream":
                after = _query_int(query, "after", 0, 0, 2_000_000_000)
                self._stream_events(parts[3], after)
                return
            if path in {"/api/v1/control/tools", "/api/v1/control/tools/policy"}:
                if not self._authorized(query):
                    return
                control = self._control_for(query)
                if control is None:
                    self._send_json({"error": "control_plane_unavailable"}, HTTPStatus.NOT_FOUND); return
                self._send_json(getattr(control, "snapshot_dict" if path.endswith("tools") else "policy_dict")()); return
            if path == "/api/v1/experiments/knobs":
                self._send_json({"knobs": [knob.to_dict() for knob in KNOBS], "applies_next_run": True}); return
            if path == "/api/v1/outcomes":
                limit = _query_int(query, "limit", 10_000, 1, 50_000)
                self._send_json({"outcomes": [o.to_dict() for o in self.dashboard.store.outcomes(limit=limit)]}); return
            if path == "/api/v1/slo":
                self._send_json(self.dashboard.store.slo()); return
            if path == "/api/v1/business-flows":
                self._send_json(self.dashboard.store.business_flows(
                    session_id=_query_string(query, "session_id"), run_id=_query_string(query, "run_id")))
                return
            if path == "/api/v1/trace-diff":
                self._send_json(self.dashboard.store.trace_diff(
                    _query_string(query, "success_run_id"), _query_string(query, "failed_run_id")))
                return
            if path == "/api/v1/reliability":
                self._send_json(self.dashboard.store.reliability()); return
            if path == "/api/v1/llm-latency":
                self._send_json(self.dashboard.store.llm_latency()); return
            if path == "/api/v1/token-budget":
                self._send_json(self.dashboard.store.token_budget()); return
            if path == "/api/v1/error-rates":
                self._send_json(self.dashboard.store.error_rates()); return
            if path == "/api/v1/retry-rates":
                self._send_json(self.dashboard.store.retry_rates()); return
            if path == "/api/v1/loop-depth":
                self._send_json(self.dashboard.store.loop_depth()); return
            if path == "/api/v1/memory-operations":
                self._send_json(self.dashboard.store.memory_operations(
                    run_id=_query_string(query, "run_id"), session_id=_query_string(query, "session_id"),
                    trace_id=_query_string(query, "trace_id"), turn_id=_query_string(query, "turn_id"),
                    operation=_query_string(query, "operation"), action=_query_string(query, "action"),
                    memory_id=_query_string(query, "memory_id"), status=_query_string(query, "status"),
                    order=_query_string(query, "order") or "desc", include_user=_query_string(query, "include_user") in {"1", "true", "yes"}, limit=_query_int(query, "limit", 500, 1, 2000)))
                return
            if path == "/api/v1/logs":
                self._send_json({"logs": self.dashboard.store.logs(
                    limit=_query_int(query, "limit", 500, 1, 2000),
                    run_id=_query_string(query, "run_id"),
                    trace_id=_query_string(query, "trace_id"),
                    session_id=_query_string(query, "session_id"),
                    severity_min=_query_string(query, "severity"),
                    source=_query_string(query, "source"),
                    query_text=_query_string(query, "q"),
                    order=_query_string(query, "order"),
                )})
                return
            if path == "/api/v1/circuit-breakers":
                live = self._live()
                self._send_json({"live": bool(live), "updated_at": live.get("updated_at", 0), "circuit_breakers": live.get("circuit_breakers", [])}); return
            if path == "/api/v1/experiments/active":
                profile_path = self.dashboard.store.profile_path
                profile = (
                    load_profile(profile_path)
                    if profile_path.is_file() else empty_profile()
                )
                self._send_json({
                    "profile": profile.to_dict(),
                    "warnings": list(profile_warnings(profile)),
                    "path": str(profile_path),
                    "applies_next_run": True,
                })
                return
            self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)
        except KeyError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
        except (ValueError, ExperimentError) as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            self._send_json(
                {"error": f"internal_error: {type(exc).__name__}"},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
    def _dispatch_put(self) -> None:
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query, keep_blank_values=True)
        if not self._authorized(query):
            self._send_json({"error": "unauthorized"}, HTTPStatus.UNAUTHORIZED); return
        if not self._same_origin():
            self._send_json({"error": "origin_rejected"}, HTTPStatus.FORBIDDEN); return
        parts = [part for part in parsed.path.split("/") if part]
        visible_output = len(parts) == 5 and parts[:3] == ["api", "v1", "runs"] and parts[4] == "visible-output"
        if parsed.path not in {
            "/api/v1/experiments/active",
            "/api/v1/outcomes",
            "/api/v1/control/tools/policy",
        } and not visible_output:
            self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND); return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY_BYTES:
            self._send_json(
                {"error": "invalid_body_size"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return
        try:
            raw = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(
                {"error": f"invalid_json: {exc}"}, HTTPStatus.BAD_REQUEST)
            return
        if not isinstance(raw, Mapping):
            self._send_json(
                {"error": "body must be an object"}, HTTPStatus.BAD_REQUEST)
            return
        if parsed.path == "/api/v1/control/tools/policy":
            if not self._authorized(query):
                return
            control = self._control_for(query)
            if control is None:
                self._send_json(
                    {"error": "control_plane_unavailable"},
                    HTTPStatus.NOT_FOUND)
                return
            try:
                updated = getattr(control, "update_policy")(raw)
            except (TypeError, ValueError) as exc:
                self._send_json(
                    {"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            except OSError as exc:
                self._send_json(
                    {"error": f"policy_write_failed: {exc}"},
                    HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            self._send_json(updated); return
        if visible_output:
            try:
                observation = self.dashboard.store.record_visible_output(parts[3], raw)
            except KeyError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND); return
            except (TypeError, ValueError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST); return
            except OSError as exc:
                self._send_json({"error": f"visibility_write_failed: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR); return
            self._send_json({"observation": observation}); return
        if parsed.path == "/api/v1/outcomes":
            try:
                outcome = self.dashboard.store.record_outcome(raw)
            except (TypeError, ValueError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST); return
            except OSError as exc:
                self._send_json({"error": f"outcome_write_failed: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR); return
            self._send_json({"outcome": outcome.to_dict()}); return
        try:
            profile = profile_from_mapping({str(key): value for key, value in raw.items()})
            save_profile(self.dashboard.store.profile_path, profile)
        except ExperimentError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST); return
        except OSError as exc:
            self._send_json({"error": f"profile_write_failed: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR); return
        self._send_json({
            "profile": profile.to_dict(),
            "warnings": list(profile_warnings(profile)),
            "applies_next_run": True,
        })
    def _dispatch_post(self) -> None:
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query, keep_blank_values=True)
        if not self._authorized(query):
            self._send_json({"error": "unauthorized"}, HTTPStatus.UNAUTHORIZED); return
        if not self._same_origin():
            self._send_json({"error": "origin_rejected"}, HTTPStatus.FORBIDDEN); return
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) == 5 and parts[:3] == ["api", "v1", "runs"] and parts[4] in {"summary", "failure-diagnosis"}:
            is_diagnosis = parts[4] == "failure-diagnosis"
            service = (self.dashboard.diagnosis_service or DiagnosisService(self.dashboard.store.workspace_root)) if is_diagnosis else self.dashboard.summary_service
            if service is None:
                self._send_json({"error": "summary_disabled"}, HTTPStatus.FORBIDDEN); return
            try:
                body = dict(self._read_json_body()) if self.headers.get("Content-Length", "0") not in {"", "0"} else {}
                events = self.dashboard.store.read_events(parts[3], after=0, limit=50_000)
                if is_diagnosis:
                    contract = self.dashboard.store.get_run(parts[3]).get("agent_contract")
                    contract_map = contract if isinstance(contract, Mapping) else None
                    action = str(body.get("action") or "export_regression")
                    if action == "plan_repair":
                        result = getattr(service, "plan_repair")(parts[3], events, contract=contract_map, edit=str(body.get("edit") or ""), instruction=str(body.get("instruction") or ""))
                    elif action == "judge":
                        from krelcode.state.session.controller import DiagnosisJudgeService
                        diagnosis = getattr(service, "diagnose_run")(parts[3], events, contract=contract_map)
                        result = DiagnosisJudgeService(self.dashboard.store.workspace_root).judge_run(parts[3], events, diagnosis=diagnosis, force=bool(body.get("force")))
                    elif action == "judge_calibration":
                        from krelcode.state.session.task_recovery import evaluate_judge_predictions, load_judge_calibration_from_regression_cases
                        raw_preds = body.get("predictions"); preds = [x for x in raw_preds if isinstance(x, Mapping)] if isinstance(raw_preds, list) else []
                        if str(body.get("source") or "") == "regression_cases":
                            result = load_judge_calibration_from_regression_cases(self.dashboard.store.workspace_root, preds)
                        else:
                            raw_cases = body.get("cases"); cases = [x for x in raw_cases if isinstance(x, Mapping)] if isinstance(raw_cases, list) else []
                            result = evaluate_judge_predictions(cases, preds)
                    elif action == "multi_judge":
                        from krelcode.state.session.checkpoint import aggregate_judge_reports
                        raw_reports = body.get("reports"); reports = [x for x in raw_reports if isinstance(x, Mapping)] if isinstance(raw_reports, list) else []
                        result = aggregate_judge_reports(parts[3], reports)
                    elif action == "parallel_judge":
                        from krelcode.state.session.controller import RubricJudgeProvider, StrictRubricJudgeProvider, run_parallel_judges
                        diagnosis = getattr(service, "diagnose_run")(parts[3], events, contract=contract_map)
                        result = run_parallel_judges(self.dashboard.store.workspace_root, [RubricJudgeProvider(), StrictRubricJudgeProvider()], parts[3], events, diagnosis=diagnosis, timeout_seconds=float(str(body.get("timeout_seconds") or 5.0)))
                    elif action == "validate_judge_constraints":
                        from krelcode.state.session.task_recovery import validate_judge_constraints
                        raw_proposals = body.get("proposals")
                        proposals = [x for x in raw_proposals if isinstance(x, Mapping)] if isinstance(raw_proposals, list) else []
                        result = validate_judge_constraints(proposals, events)
                    elif action == "validate_repair":
                        candidate_id = str(body.get("candidate_run_id") or "")
                        candidate_events = self.dashboard.store.read_events(candidate_id, after=0, limit=50_000) if candidate_id else body.get("candidate_events")
                        result = getattr(service, "validate_repair")(parts[3], events, candidate_events=candidate_events if isinstance(candidate_events, list) else None, candidate_run_id=candidate_id, contract=contract_map, edit=str(body.get("edit") or ""), instruction=str(body.get("instruction") or ""), approval=bool(body.get("approval")))
                    else:
                        result = getattr(service, "export_regression")(parts[3], events, contract=contract_map)
                else:
                    result = getattr(service, "summarize_run")(parts[3], events, force=bool(body.get("force")))
            except (TypeError, ValueError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST); return
            except Exception as exc:
                code = str(getattr(exc, "code", "summary_error"))
                status = HTTPStatus.FORBIDDEN if code == "summary_disabled" else HTTPStatus.BAD_REQUEST if code == "summary_budget_exhausted" else HTTPStatus.BAD_GATEWAY
                self._send_json({"error": str(exc), "code": code}, status); return
            self._send_json(result); return
        if (len(parts) == 6 and parts[:3] == ["api", "v1", "runs"]
                and parts[4] == "time-travel"
                and parts[5] in {"replay", "fork", "workspace-restore"}):
            try:
                body = dict(self._read_json_body())
                sequence = (int(body["sequence"])
                            if body.get("sequence") is not None else None)
                if parts[5] == "replay":
                    result = time_travel_replay(
                        self.dashboard.store.workspace_root,
                        run_id=parts[3], sequence=sequence)
                elif parts[5] == "fork":
                    if sequence is None:
                        raise ValueError("fork 需要 sequence")
                    result = time_travel_fork(
                        self.dashboard.store.workspace_root,
                        run_id=parts[3], sequence=sequence,
                        edit=str(body.get("edit") or ""),
                        instruction=str(body.get("instruction") or ""))
                else:
                    snapshot_id = str(body.get("snapshot_id") or "")
                    if not snapshot_id:
                        raise ValueError("workspace-restore 需要 snapshot_id")
                    result = time_travel_workspace_restore(
                        self.dashboard.store.workspace_root,
                        snapshot_id=snapshot_id,
                        mode=str(body.get("mode") or "abort"),
                        force=bool(body.get("force")),
                        delete_extra=bool(body.get("delete_extra")))
            except (TypeError, ValueError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except OSError as exc:
                self._send_json(
                    {"error": f"time_travel_write_failed: {exc}"},
                    HTTPStatus.INTERNAL_SERVER_ERROR)
            else:
                self._send_json(result); return
        if (
            len(parts) == 6
            and parts[:4] == ["api", "v1", "control", "tools"]
            and parts[5] in {"trust", "revoke"}
        ):
            if not self._authorized(query):
                return
            control = self._control_for(query)
            if control is None:
                self._send_json(
                    {"error": "control_plane_unavailable"},
                    HTTPStatus.NOT_FOUND)
                return
            name = parts[4]
            try:
                if parts[5] == "trust":
                    ok = getattr(control, "trust")(name)
                else:
                    ok = getattr(control, "revoke")(name)
            except (TypeError, ValueError) as exc:
                self._send_json(
                    {"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"name": name, "changed": bool(ok)}); return
        self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)
    def _read_json_body(self) -> Mapping[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY_BYTES:
            raise ValueError("invalid_body_size")
        try:
            raw = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid_json: {exc}") from exc
        if not isinstance(raw, Mapping):
            raise ValueError("body must be an object")
        return raw
    def _stream_events(self, run_id: str, after: int) -> None:
        run_id = safe_run_id(run_id)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        cursor = after
        last_event_id = self.headers.get("Last-Event-ID", "").strip()
        if last_event_id:
            try:
                cursor = max(cursor, int(last_event_id))
            except ValueError:
                pass
        heartbeat = time.monotonic()
        try:
            self.wfile.write(
                f"event: ready\ndata: "
                f"{json.dumps({'run_id': run_id, 'after': cursor})}\n\n"
                .encode("utf-8"))
            self.wfile.flush()
            while True:
                events = self.dashboard.store.events_after(
                    run_id, cursor, limit=1_000)
                for envelope in events:
                    cursor = envelope.sequence
                    data = json.dumps(
                        envelope.to_dict(), ensure_ascii=False,
                        separators=(",", ":"))
                    self.wfile.write(
                        f"id: {cursor}\nevent: agent-event\ndata: {data}\n\n"
                        .encode("utf-8"))
                if events:
                    self.wfile.flush()
                    heartbeat = time.monotonic()
                elif time.monotonic() - heartbeat >= 15.0:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
                    heartbeat = time.monotonic()
                time.sleep(0.35)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
    def _supplied_token(self, query: Mapping[str, Sequence[str]]) -> str:
        authorization = self.headers.get("Authorization", "")
        if authorization.startswith("Bearer "):
            supplied = authorization.removeprefix("Bearer ").strip()
            if supplied:
                return supplied
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:
            cookie = SimpleCookie()
        morsel = cookie.get(COOKIE_NAME)
        if morsel is not None and morsel.value:
            return morsel.value
        values = query.get("token") or ()
        return str(values[0]) if values else ""
    def _authorized(self, query: Mapping[str, Sequence[str]]) -> bool:
        supplied = self._supplied_token(query)
        return hmac.compare_digest(supplied, self.dashboard.token)
    def _query_token_valid(self, query: Mapping[str, Sequence[str]]) -> bool:
        """只在 URL 里带了正确 token 时才为真（cookie/header 不算）。"""
        values = query.get("token") or ()
        supplied = str(values[0]) if values else ""
        return bool(supplied) and hmac.compare_digest(
            supplied, self.dashboard.token)
    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        host = self.headers.get("Host", "")
        return bool(host and origin in {f"http://{host}", f"https://{host}"})

    def _serve_static(self, name: str, *, set_cookie: bool = False) -> None:
        if name not in {"index.html", "app.js", "style.css"}:
            self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND); return
        path = STATIC_ROOT / name
        try:
            content = path.read_bytes()
        except OSError:
            self._send_json({"error": "asset_missing"}, HTTPStatus.NOT_FOUND); return
        content_type = {
            "index.html": "text/html; charset=utf-8",
            "app.js": "text/javascript; charset=utf-8",
            "style.css": "text/css; charset=utf-8",
        }[name]
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        if set_cookie:
            self.send_header(
                "Set-Cookie",
                f"{COOKIE_NAME}={self.dashboard.token}; "
                "Path=/; HttpOnly; SameSite=Strict",
            )
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(content)
    def _send_download(
        self,
        payload: bytes,
        filename: str,
        content_type: str = "application/json",
    ) -> None:
        """以附件形式下发（trace 导出给 issue/工单用）。"""
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header(
            "Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)
    def _send_json(
        self,
        value: Mapping[str, object],
        status: HTTPStatus = HTTPStatus.OK,
    ) -> None:
        body = json.dumps(
            value, ensure_ascii=False, separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)
def _export_name(run_id: str, qualifier: str, kind: str) -> str:
    """导出文件名：只保留安全字符（run/trace id 会进 Content-Disposition）。"""
    def safe(text: object) -> str:
        return "".join(
            char for char in str(text) if char.isalnum() or char in "-_")
    parts = ["krelcode", safe(run_id)[:24], safe(qualifier)[:16], kind]
    return "-".join(part for part in parts if part) + ".json"
def _as_float(value: object) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, (str, bytes, bytearray)):
        try:
            return float(value)
        except ValueError:
            return 0.0
    return 0.0
def _as_int(value: object) -> int:
    """把事件/内存里的数字安全转成 int（None/字符串/float 都容忍）。"""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, (str, bytes, bytearray)):
        try:
            return int(value)
        except ValueError:
            return 0
    return 0
def _query_int(
    query: Mapping[str, Sequence[str]],
    key: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    values = query.get(key) or ()
    try:
        parsed = int(values[0]) if values else default
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(parsed, maximum))
def _query_string(
    query: Mapping[str, Sequence[str]],
    key: str,
) -> str:
    values = query.get(key) or ()
    return str(values[0]).strip() if values else ""
__all__ = ["DashboardHTTPServer"]
