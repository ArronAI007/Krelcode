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

from .auth import ROLE_ADMIN, ROLE_OPERATOR, ROLE_VIEWER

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
        tenant_control: object | None = None,
        authenticator: object | None = None,
    ) -> None:
        self.store = store
        self.token = token
        self.control = control
        self.tenant_control = tenant_control
        if authenticator is None:
            from .auth import LocalRoleAuthenticator

            authenticator = LocalRoleAuthenticator(token)
        self.authenticator = authenticator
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

    def _tenant_id(self, query: Mapping[str, list[str]]) -> str:
        requested = _query_string(query, "tenant_id")
        if requested:
            return requested
        if self.dashboard.tenant_control is not None:
            default = getattr(self.dashboard.tenant_control, "default_tenant")
            if callable(default):
                return str(default() or "")
        return ""

    def _control_for(self, query: Mapping[str, list[str]]) -> object | None:
        tenant_id = self._tenant_id(query)
        directory = self.dashboard.tenant_control
        if directory is not None:
            resolve = getattr(directory, "control")
            if callable(resolve):
                return cast(object | None, resolve(tenant_id))
            return None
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
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", "/")
            self.send_header(
                "Set-Cookie",
                f"{COOKIE_NAME}={self.dashboard.token}; "
                "Path=/; HttpOnly; SameSite=Strict",
            )
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        if not self._authorized(query):
            self._send_json({"error": "unauthorized"}, HTTPStatus.UNAUTHORIZED)
            return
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
                self._send_json({
                    "runs": self.dashboard.store.list_runs(limit=limit)})
                return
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
                self._send_json(self.dashboard.store.get_run(parts[3]))
                return
            if (
                len(parts) == 5
                and parts[:3] == ["api", "v1", "runs"]
                and parts[4] == "events"
            ):
                after = _query_int(query, "after", 0, 0, 2_000_000_000)
                limit = _query_int(query, "limit", 10_000, 1, 50_000)
                self._send_json({
                    "events": self.dashboard.store.read_events(
                        parts[3], after=after, limit=limit)})
                return
            if (
                len(parts) == 5
                and parts[:3] == ["api", "v1", "runs"]
                and parts[4] == "trace"
            ):
                self._send_json(
                    self.dashboard.store.semantic_trace(parts[3]))
                return
            if (
                len(parts) == 5
                and parts[:3] == ["api", "v1", "runs"]
                and parts[4] == "health"
            ):
                self._send_json(
                    self.dashboard.store.execution_health(parts[3]))
                return
            if (
                len(parts) == 5
                and parts[:3] == ["api", "v1", "runs"]
                and parts[4] == "diagnosis"
            ):
                self._send_json(
                    self.dashboard.store.tool_execution_diagnosis(parts[3]))
                return
            if (
                len(parts) == 5
                and parts[:3] == ["api", "v1", "runs"]
                and parts[4] == "application"
            ):
                self._send_json(
                    self.dashboard.store.application(parts[3]).to_dict())
                return
            if (
                len(parts) == 5
                and parts[:3] == ["api", "v1", "runs"]
                and parts[4] == "channel"
            ):
                self._send_json(self.dashboard.store.channel(parts[3]))
                return
            if (
                len(parts) == 5
                and parts[:3] == ["api", "v1", "runs"]
                and parts[4] == "release"
            ):
                self._send_json(
                    self.dashboard.store.runtime_release(parts[3]).to_dict())
                return
            if (
                len(parts) == 5
                and parts[:3] == ["api", "v1", "runs"]
                and parts[4] == "stream"
            ):
                after = _query_int(query, "after", 0, 0, 2_000_000_000)
                self._stream_events(parts[3], after)
                return
            if path == "/api/v1/control/tenants":
                if not self._require_role(query, ROLE_ADMIN):
                    return
                directory = self.dashboard.tenant_control
                if directory is None:
                    self._send_json({"tenants": []})
                    return
                list_tenants = getattr(directory, "list_tenants")
                self._send_json({"tenants": list(list_tenants())})
                return
            if path == "/api/v1/control/audit":
                if not self._require_role(query, ROLE_ADMIN):
                    return
                directory = self.dashboard.tenant_control
                if directory is None:
                    self._send_json({"audit": []})
                    return
                audit = getattr(directory, "audit")
                self._send_json({"audit": list(audit(
                    limit=_query_int(query, "limit", 100, 1, 1_000)))})
                return
            if path == "/api/v1/control/audit/export":
                if not self._require_role(query, ROLE_ADMIN):
                    return
                directory = self.dashboard.tenant_control
                if directory is None:
                    self._send_json(
                        {"error": "tenant_control_unavailable"},
                        HTTPStatus.NOT_FOUND)
                    return
                audit = list(getattr(directory, "audit")(limit=10_000))
                body = "".join(
                    json.dumps(item, ensure_ascii=False,
                               separators=(",", ":")) + "\n"
                    for item in audit
                ).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header(
                    "Content-Type", "application/x-ndjson; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header(
                    "Content-Disposition",
                    'attachment; filename="krelcode-control-audit.jsonl"',
                )
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/v1/control/tools":
                if not self._require_role(query, ROLE_VIEWER):
                    return
                control = self._control_for(query)
                if control is None:
                    self._send_json(
                        {"error": "control_plane_unavailable"},
                        HTTPStatus.NOT_FOUND)
                    return
                self._send_json(getattr(control, "snapshot_dict")())
                return
            if path == "/api/v1/control/tools/policy":
                if not self._require_role(query, ROLE_VIEWER):
                    return
                control = self._control_for(query)
                if control is None:
                    self._send_json(
                        {"error": "control_plane_unavailable"},
                        HTTPStatus.NOT_FOUND)
                    return
                self._send_json(getattr(control, "policy_dict")())
                return
            if path == "/api/v1/experiments/knobs":
                self._send_json({
                    "knobs": [knob.to_dict() for knob in KNOBS],
                    "applies_next_run": True,
                })
                return
            if path == "/api/v1/outcomes":
                self._send_json({
                    "outcomes": [
                        outcome.to_dict()
                        for outcome in self.dashboard.store.outcomes(
                            limit=_query_int(
                                query, "limit", 10_000, 1, 50_000))
                    ],
                })
                return
            if path == "/api/v1/slo":
                self._send_json(self.dashboard.store.slo())
                return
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
            self._send_json({"error": "unauthorized"}, HTTPStatus.UNAUTHORIZED)
            return
        if not self._same_origin():
            self._send_json({"error": "origin_rejected"}, HTTPStatus.FORBIDDEN)
            return
        parts = [part for part in parsed.path.split("/") if part]
        visible_output = (
            len(parts) == 5
            and parts[:3] == ["api", "v1", "runs"]
            and parts[4] == "visible-output"
        )
        if parsed.path not in {
            "/api/v1/experiments/active",
            "/api/v1/outcomes",
            "/api/v1/control/tools/policy",
        } and not visible_output:
            self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)
            return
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
            if not self._require_role(query, ROLE_OPERATOR):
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
            self._send_json(updated)
            return
        if visible_output:
            try:
                observation = self.dashboard.store.record_visible_output(
                    parts[3], raw)
            except KeyError as exc:
                self._send_json(
                    {"error": str(exc)}, HTTPStatus.NOT_FOUND)
                return
            except (TypeError, ValueError) as exc:
                self._send_json(
                    {"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            except OSError as exc:
                self._send_json(
                    {"error": f"visibility_write_failed: {exc}"},
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                )
                return
            self._send_json({"observation": observation})
            return
        if parsed.path == "/api/v1/outcomes":
            try:
                outcome = self.dashboard.store.record_outcome(raw)
            except (TypeError, ValueError) as exc:
                self._send_json(
                    {"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            except OSError as exc:
                self._send_json(
                    {"error": f"outcome_write_failed: {exc}"},
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                )
                return
            self._send_json({"outcome": outcome.to_dict()})
            return
        try:
            profile = profile_from_mapping(
                {str(key): value for key, value in raw.items()})
            save_profile(self.dashboard.store.profile_path, profile)
        except ExperimentError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        except OSError as exc:
            self._send_json(
                {"error": f"profile_write_failed: {exc}"},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return
        self._send_json({
            "profile": profile.to_dict(),
            "warnings": list(profile_warnings(profile)),
            "applies_next_run": True,
        })

    def _dispatch_post(self) -> None:
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query, keep_blank_values=True)
        if not self._authorized(query):
            self._send_json({"error": "unauthorized"}, HTTPStatus.UNAUTHORIZED)
            return
        if not self._same_origin():
            self._send_json({"error": "origin_rejected"}, HTTPStatus.FORBIDDEN)
            return
        parts = [part for part in parsed.path.split("/") if part]
        if (
            len(parts) == 4
            and parts[:4] == ["api", "v1", "control", "tenants"]
        ):
            if not self._require_role(query, ROLE_ADMIN):
                return
            directory = self.dashboard.tenant_control
            if directory is None:
                self._send_json(
                    {"error": "tenant_control_unavailable"},
                    HTTPStatus.NOT_FOUND)
                return
            try:
                raw = self._read_json_body()
            except (TypeError, ValueError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            try:
                created = getattr(directory, "create")(
                    str(raw.get("name") or ""),
                    role=str(raw.get("role") or "member"),
                )
            except (TypeError, ValueError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json(created)
            return
        if (
            len(parts) == 6
            and parts[:4] == ["api", "v1", "control", "roles"]
            and parts[5] == "rotate"
        ):
            if not self._require_role(query, ROLE_ADMIN):
                return
            authenticator = getattr(self.dashboard, "authenticator", None)
            rotate = getattr(authenticator, "rotate", None)
            if not callable(rotate):
                self._send_json(
                    {"error": "role_rotation_unavailable"},
                    HTTPStatus.NOT_FOUND)
                return
            try:
                token = rotate(parts[4])
            except (TypeError, ValueError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({
                "role": parts[4],
                "token": token,
                "token_shown_once": True,
            })
            return
        if (
            len(parts) == 6
            and parts[:4] == ["api", "v1", "control", "tenants"]
            and parts[5] == "rotate"
        ):
            if not self._require_role(query, ROLE_ADMIN):
                return
            directory = self.dashboard.tenant_control
            if directory is None:
                self._send_json(
                    {"error": "tenant_control_unavailable"},
                    HTTPStatus.NOT_FOUND)
                return
            raw = self._read_json_body()
            try:
                rotated = getattr(directory, "rotate")(
                    str(raw.get("tenant_id") or parts[4]))
            except (TypeError, ValueError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json(rotated)
            return
        if (
            len(parts) == 6
            and parts[:4] == ["api", "v1", "control", "tools"]
            and parts[5] in {"trust", "revoke"}
        ):
            if not self._require_role(query, ROLE_OPERATOR):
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
            self._send_json({"name": name, "changed": bool(ok)})
            return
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

    def _role(self, query: Mapping[str, Sequence[str]]) -> Optional[str]:
        authenticator = getattr(self.dashboard, "authenticator", None)
        supplied = self._supplied_token(query)
        if authenticator is None:
            return (
                ROLE_ADMIN
                if hmac.compare_digest(supplied, self.dashboard.token)
                else None
            )
        role_for = getattr(authenticator, "role_for")
        return cast(Optional[str], role_for(supplied))

    def _authorized(self, query: Mapping[str, Sequence[str]]) -> bool:
        return self._role(query) is not None

    def _require_role(
        self,
        query: Mapping[str, Sequence[str]],
        minimum: str,
    ) -> bool:
        from .auth import role_at_least

        if role_at_least(self._role(query), minimum):
            return True
        self._send_json({"error": "forbidden"}, HTTPStatus.FORBIDDEN)
        return False

    def _query_token_valid(self, query: Mapping[str, Sequence[str]]) -> bool:
        return self._role(query) is not None

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        host = self.headers.get("Host", "")
        return bool(host and origin in {f"http://{host}", f"https://{host}"})

    def _serve_static(self, name: str) -> None:
        if name not in {"index.html", "app.js", "style.css"}:
            self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)
            return
        path = STATIC_ROOT / name
        try:
            content = path.read_bytes()
        except OSError:
            self._send_json({"error": "asset_missing"}, HTTPStatus.NOT_FOUND)
            return
        content_type = {
            "index.html": "text/html; charset=utf-8",
            "app.js": "text/javascript; charset=utf-8",
            "style.css": "text/css; charset=utf-8",
        }[name]
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(content)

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
