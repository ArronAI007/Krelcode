"""AG-UI HTTP/SSE transport handler."""

from __future__ import annotations

import hmac
import json
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs, urlsplit

from ..contracts.a2ui import A2UIAction
from ..contracts.agui import (
    AGUI_CUSTOM,
    AGUI_RUN_ERROR,
    AGUI_RUN_FINISHED,
    AGUI_RUN_STARTED,
    AGUI_STATE_SNAPSHOT,
    AGUIEvent,
)
from krelcode.contracts.agui_derivation import agui_event
from .agui import AGUIRunRequest
from .agui_utils import int_value
from .task_events import decode_task_event

def make_handler(
    gateway: Any,
    error_type: type[Exception],
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "KrelcodeAGUI/1"

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            if parsed.path == f"{gateway.config.path}/healthz":
                self._send_json(HTTPStatus.OK, gateway.health())
                return
            if parsed.path in {"/ui", "/ui/"}:
                self._send_static("agui_ui.html", "text/html; charset=utf-8")
                return
            if parsed.path == "/ui/agui.js":
                self._send_static(
                    "agui_ui.js", "application/javascript; charset=utf-8")
                return
            if parsed.path == "/ui/agui.css":
                self._send_static("agui_ui.css", "text/css; charset=utf-8")
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        def do_POST(self) -> None:
            parsed = urlsplit(self.path)
            if parsed.path == gateway.config.path:
                self._stream_run(parsed.query)
                return
            if parsed.path == f"{gateway.config.path}/action":
                self._action(parsed.query)
                return
            if parsed.path == f"{gateway.config.path}/ack":
                self._ack(parsed.query)
                return
            if parsed.path == f"{gateway.config.path}/control":
                self._control(parsed.query)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        def _stream_run(self, query: str) -> None:
            if not self._authorized(query):
                self._send_json(
                    HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return
            try:
                raw = self._read_json()
                request = AGUIRunRequest.from_mapping(raw)
                handle = gateway.call(gateway.begin_run(request))
            except (ValueError, error_type) as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            except Exception as exc:
                gateway.log(
                    f"[agui:gateway] begin run failed: "
                    f"{type(exc).__name__}: {exc}")
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": "internal_error"},
                )
                return
            self._stream(handle)

        def _stream(self, handle: Any) -> None:
            mapper = gateway.mapper(handle)
            cursor = handle.after_sequence
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            heartbeat = time.monotonic()
            terminal = False
            try:
                if cursor > 0:
                    self._write_event(agui_event(
                        AGUI_RUN_STARTED,
                        threadId=handle.thread_id,
                        runId=handle.run_id,
                        taskId=handle.task_id,
                        continued=True,
                    ))
                if handle.snapshot_required:
                    snapshot = gateway.call(
                        gateway.recovery_snapshot(handle))
                    self._write_event(agui_event(
                        AGUI_STATE_SNAPSHOT,
                        event_id=f"{handle.task_id}:snapshot",
                        cursor=f"{handle.task_id}:{snapshot.cursor}",
                        threadId=handle.thread_id,
                        runId=handle.run_id,
                        taskId=handle.task_id,
                        snapshot=dict(snapshot.state),
                    ))
                    self._write_event(agui_event(
                        AGUI_CUSTOM,
                        event_id=f"{handle.task_id}:recovery",
                        cursor=f"{handle.task_id}:{snapshot.cursor}",
                        threadId=handle.thread_id,
                        runId=handle.run_id,
                        taskId=handle.task_id,
                        name="krelcode.recovery",
                        value=dict(snapshot.summary()),
                    ))
                    for pending in snapshot.pending_events:
                        gateway.register_a2ui_event(handle, pending)
                        for item in mapper.map(handle.binding, pending):
                            self._write_event(item)
                    cursor = snapshot.cursor
                    gateway.record_cursor(handle, cursor)
                elif cursor > 0:
                    gateway.call(gateway.reconcile_action_grants(handle))
                while True:
                    page = gateway.call(gateway.task_page(
                        handle.task_id,
                        after_sequence=cursor,
                    ))
                    for record in page.records:
                        sequence = int_value(record.get("sequence"))
                        event = decode_task_event(record)
                        if event is not None:
                            gateway.register_a2ui_event(handle, event)
                            for item in mapper.map(handle.binding, event):
                                self._write_event(item)
                        cursor = max(cursor, sequence)
                        gateway.record_cursor(handle, cursor)
                    if page.records:
                        heartbeat = time.monotonic()
                        continue
                    if page.terminal:
                        terminal = True
                        break
                    if time.monotonic() - heartbeat >= 15.0:
                        self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
                        heartbeat = time.monotonic()
                    time.sleep(gateway.config.poll_interval_seconds)
                for item in mapper.finish_stream():
                    self._write_event(item)
                if not mapper.terminal_emitted:
                    if page.status == "failed":
                        self._write_event(agui_event(
                            AGUI_RUN_ERROR,
                            threadId=handle.thread_id,
                            runId=handle.run_id,
                            taskId=handle.task_id,
                            message="Task failed",
                            code="task_failed",
                        ))
                    else:
                        self._write_event(agui_event(
                            AGUI_RUN_FINISHED,
                            threadId=handle.thread_id,
                            runId=handle.run_id,
                            taskId=handle.task_id,
                            outcome=page.status,
                        ))
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            finally:
                if terminal:
                    gateway.release_binding(handle)
                self.close_connection = True

        def _action(self, query: str) -> None:
            if not self._authorized(query):
                self._send_json(
                    HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return
            try:
                raw = self._read_json()
                action = A2UIAction.from_mapping(raw)
                result = gateway.call(gateway.handle_action(action))
            except PermissionError as exc:
                self._send_json(
                    HTTPStatus.FORBIDDEN, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            except Exception as exc:
                gateway.log(
                    f"[agui:gateway] action failed: "
                    f"{type(exc).__name__}: {exc}")
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": "internal_error"},
                )
                return
            self._send_json(HTTPStatus.OK, result)

        def _ack(self, query: str) -> None:
            if not self._authorized(query):
                self._send_json(
                    HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return
            try:
                raw = self._read_json()
                result = gateway.acknowledge_cursor(
                    thread_id=str(raw.get("threadId") or ""),
                    task_id=str(raw.get("taskId") or ""),
                    cursor=int_value(raw.get("cursor")),
                    event_id=str(raw.get("eventId") or ""),
                    user_id=str(raw.get("userId") or ""),
                )
            except PermissionError as exc:
                self._send_json(
                    HTTPStatus.FORBIDDEN, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, result)

        def _control(self, query: str) -> None:
            if not self._authorized(query):
                self._send_json(
                    HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return
            try:
                raw = self._read_json()
                receipt = gateway.call(gateway.handle_control(
                    thread_id=str(raw.get("threadId") or ""),
                    task_id=str(raw.get("taskId") or ""),
                    action=str(raw.get("action") or ""),
                    request_id=str(raw.get("requestId") or ""),
                    reason=str(raw.get("reason") or ""),
                    user_id=str(raw.get("userId") or ""),
                ))
            except PermissionError as exc:
                self._send_json(
                    HTTPStatus.FORBIDDEN, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(
                HTTPStatus.OK if receipt.accepted else HTTPStatus.CONFLICT,
                receipt.to_dict(),
            )

        def _read_json(self) -> Mapping[str, object]:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError as exc:
                raise ValueError("Content-Length 无效") from exc
            if length <= 0:
                raise ValueError("请求体为空")
            if length > gateway.config.max_body_bytes:
                raise ValueError("请求体超过 AG-UI Gateway 限制")
            body = self.rfile.read(length)
            try:
                raw = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("请求体不是有效 JSON") from exc
            if not isinstance(raw, Mapping):
                raise ValueError("请求体必须是 JSON object")
            return raw

        def _write_event(self, event: AGUIEvent) -> None:
            payload = json.dumps(
                event.to_dict(),
                ensure_ascii=False,
                separators=(",", ":"),
            )
            event_id = event.event_id or event.cursor
            if event_id:
                self.wfile.write(f"id: {event_id}\n".encode("utf-8"))
            self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
            self.wfile.flush()

        def _authorized(self, query: str) -> bool:
            expected = gateway.config.access_token
            if not expected:
                return True
            authorization = self.headers.get("Authorization", "")
            if authorization.startswith("Bearer "):
                if hmac.compare_digest(
                    authorization.removeprefix("Bearer ").strip(),
                    expected,
                ):
                    return True
            values = parse_qs(query, keep_blank_values=True)
            token = str((values.get("token") or [""])[0])
            return bool(token) and hmac.compare_digest(token, expected)

        def _send_static(self, name: str, content_type: str) -> None:
            path = Path(__file__).with_name(name)
            try:
                body = path.read_bytes()
            except OSError:
                self._send_json(
                    HTTPStatus.NOT_FOUND, {"error": "ui_asset_missing"})
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(
            self,
            status: int,
            payload: Mapping[str, object],
        ) -> None:
            body = json.dumps(
                dict(payload),
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *args: object) -> None:
            del args

    return Handler


__all__ = ["make_handler"]
