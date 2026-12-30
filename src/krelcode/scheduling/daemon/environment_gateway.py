"""Optional HTTP/SSE gateway for the public Environment API."""

from __future__ import annotations

import asyncio
import json
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping, Sequence
from urllib.parse import parse_qs, urlparse

from krelcode.contracts.environment_api import EnvironmentApiCreateRequest, EnvironmentApiError, EnvironmentApiEvent, EnvironmentApiException, EnvironmentApiPort, EnvironmentErrorCode, EnvironmentExecRequest
from krelcode.contracts.isolation import TaskCapabilityGrant


class EnvironmentHttpServer:
    def __init__(
        self,
        api: EnvironmentApiPort,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        bearer_token: str = "",
    ) -> None:
        self.api = api
        self.bearer_token = bearer_token
        gateway = self

        class Handler(_EnvironmentApiHandler):
            service = gateway

        self.server = ThreadingHTTPServer((host, int(port)), Handler)
        self._thread: threading.Thread | None = None

    @property
    def host(self) -> str:
        return str(self.server.server_address[0])

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> "EnvironmentHttpServer":
        if self._thread is not None:
            return self
        self._thread = threading.Thread(
            target=self.server.serve_forever,
            name="environment-http-gateway",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


class _EnvironmentApiHandler(BaseHTTPRequestHandler):
    service: EnvironmentHttpServer

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def log_message(self, format: str, *args: object) -> None:
        del format, args

    def _dispatch(self, method: str) -> None:
        try:
            if not self._authorized():
                self._write(
                    HTTPStatus.UNAUTHORIZED,
                    {"error": {"code": "unauthorized", "message": "unauthorized"}},
                )
                return
            parsed = urlparse(self.path)
            parts = [item for item in parsed.path.split("/") if item]
            query = parse_qs(parsed.query)
            payload = self._payload()
            result, status = self._route(
                method, parts, query, payload)
            self._write(status, result)
        except _SseResponse as response:
            self._write_sse(response.events)
        except EnvironmentApiException as exc:
            status = (
                HTTPStatus.NOT_FOUND
                if exc.error.code is EnvironmentErrorCode.ENVIRONMENT_NOT_FOUND
                or exc.error.code is EnvironmentErrorCode.TEMPLATE_NOT_FOUND
                else HTTPStatus.CONFLICT
                if exc.error.retryable
                else HTTPStatus.BAD_REQUEST
            )
            self._write(status, {"error": exc.error.to_dict()})
        except Exception as exc:
            self._write(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": {"code": "internal_error", "message": str(exc)}},
            )

    def _route(
        self,
        method: str,
        parts: list[str],
        query: Mapping[str, list[str]],
        payload: Mapping[str, object],
    ) -> tuple[Mapping[str, object], HTTPStatus]:
        api = self.service.api
        if parts == ["v1", "capacity"] and method == "GET":
            return api.capacity_snapshot(), HTTPStatus.OK
        if parts == ["v1", "templates"] and method == "GET":
            return {"items": list(api.list_templates())}, HTTPStatus.OK
        if len(parts) == 3 and parts[:2] == ["v1", "templates"]:
            value = api.get_template(
                parts[2],
                _first(query, "version", ""),
            )
            if value is None:
                raise EnvironmentApiException(EnvironmentApiError(
                    code=EnvironmentErrorCode.TEMPLATE_NOT_FOUND,
                    message="Template 不存在",
                ))
            return value, HTTPStatus.OK
        if parts == ["v1", "environments"] and method == "POST":
            request = self._create_request(payload)
            return _run(api.create(request)).to_dict(), HTTPStatus.CREATED
        if len(parts) < 3 or parts[:2] != ["v1", "environments"]:
            return {
                "error": {"code": "not_found", "message": "route not found"},
            }, HTTPStatus.NOT_FOUND
        environment_id = parts[2]
        suffix = parts[3:]
        if not suffix and method == "GET":
            return _run(api.inspect(environment_id)).to_dict(), HTTPStatus.OK
        if not suffix and method == "DELETE":
            keep = _first(query, "keep_for_reuse", "false").lower() == "true"
            return _run(api.release(
                environment_id, keep_for_reuse=keep)), HTTPStatus.OK
        if suffix == ["exec"] and method == "POST":
            return _run(api.execute(
                environment_id,
                EnvironmentExecRequest(
                    command=str(payload.get("command") or ""),
                    cwd=str(payload.get("cwd") or "."),
                    timeout_seconds=_float(
                        payload.get("timeout_seconds"), 30.0),
                    env={
                        str(key): str(value)
                        for key, value in _mapping(
                            payload.get("env")).items()
                    },
                ),
            )).to_dict(), HTTPStatus.OK
        if suffix == ["files"] and method == "GET":
            return {
                "items": [
                    item.to_dict()
                    for item in _run(api.list_files(
                        environment_id,
                        _first(query, "path", "."),
                    ))
                ],
            }, HTTPStatus.OK
        if suffix == ["file"] and method == "GET":
            return _run(api.read_file(
                environment_id,
                _first(query, "path", ""),
            )).to_dict(), HTTPStatus.OK
        if suffix == ["file"] and method == "PUT":
            return _run(api.write_file(
                environment_id,
                str(payload.get("path") or ""),
                str(payload.get("content") or ""),
                encoding=str(payload.get("encoding") or "utf-8"),
            )).to_dict(), HTTPStatus.OK
        if suffix == ["snapshot"] and method == "POST":
            return _run(api.snapshot(
                environment_id,
                purpose=str(payload.get("purpose") or ""),
            )), HTTPStatus.OK
        if suffix == ["fork"] and method == "POST":
            return {
                "items": [
                    item.to_dict()
                    for item in _run(api.fork(
                        environment_id,
                        count=_int(payload.get("count"), 1),
                    ))
                ],
            }, HTTPStatus.OK
        if suffix == ["pause"] and method == "POST":
            return _run(api.pause(environment_id)).to_dict(), HTTPStatus.OK
        if suffix == ["resume"] and method == "POST":
            return _run(api.resume(environment_id)).to_dict(), HTTPStatus.OK
        if suffix == ["matrix"] and method == "GET":
            return api.lifecycle_matrix(environment_id).to_dict(), HTTPStatus.OK
        if suffix == ["events"] and method == "GET":
            events = api.events(
                environment_id,
                after_sequence=int(_first(query, "after", "0")),
                limit=int(_first(query, "limit", "1000")),
            )
            if _first(query, "stream", "") == "1":
                raise _SseResponse(events)
            return {
                "items": [item.to_dict() for item in events],
            }, HTTPStatus.OK
        return {
            "error": {"code": "not_found", "message": "route not found"},
        }, HTTPStatus.NOT_FOUND

    def _create_request(
        self,
        payload: Mapping[str, object],
    ) -> EnvironmentApiCreateRequest:
        grant_raw = payload.get("capability_grant")
        grant = (
            TaskCapabilityGrant.from_mapping(grant_raw)
            if isinstance(grant_raw, Mapping)
            else None
        )
        return EnvironmentApiCreateRequest(
            template_id=str(payload.get("template_id") or ""),
            version=str(payload.get("version") or ""),
            workspace_id=str(payload.get("workspace_id") or ""),
            task_id=str(payload.get("task_id") or ""),
            principal_id=str(payload.get("principal_id") or ""),
            project_id=str(payload.get("project_id") or ""),
            idempotency_key=str(payload.get("idempotency_key") or ""),
            capability_grant=grant,
            ttl_seconds=_float(payload.get("ttl_seconds"), 0.0),
            metadata=(
                _mapping(payload.get("metadata"))
            ),
        )

    def _payload(self) -> Mapping[str, object]:
        length = max(0, int(self.headers.get("content-length", "0")))
        if length == 0:
            return {}
        body = self.rfile.read(length)
        try:
            value = json.loads(body)
        except json.JSONDecodeError as exc:
            raise EnvironmentApiException(EnvironmentApiError(
                code=EnvironmentErrorCode.INVALID_REQUEST,
                message="请求体不是合法 JSON",
            )) from exc
        return value if isinstance(value, Mapping) else {}

    def _authorized(self) -> bool:
        expected = self.service.bearer_token
        if not expected:
            return True
        return self.headers.get("authorization", "") == f"Bearer {expected}"

    def _write(
        self,
        status: HTTPStatus,
        payload: Mapping[str, object],
    ) -> None:
        body = json.dumps(
            payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.send_response(int(status))
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _write_sse(self, events: Sequence[EnvironmentApiEvent]) -> None:
        self.send_response(int(HTTPStatus.OK))
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.end_headers()
        for event in events:
            payload = json.dumps(
                event.to_dict(), ensure_ascii=False, sort_keys=True)
            self.wfile.write(
                f"id: {event.sequence}\nevent: {event.event_type}\n"
                f"data: {payload}\n\n".encode("utf-8"))
        self.wfile.flush()


class _SseResponse(Exception):
    def __init__(self, events: Sequence[EnvironmentApiEvent]) -> None:
        self.events = events


def _first(query: Mapping[str, list[str]], key: str, default: str) -> str:
    values = query.get(key)
    return values[0] if values else default


def _run(value: Any) -> Any:
    if hasattr(value, "__await__"):
        return asyncio.run(value)
    return value


def _int(value: object, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _float(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


# Compatibility alias (legacy naming).
EnvironmentHttpGateway = EnvironmentHttpServer

__all__ = [
    "EnvironmentHttpGateway",
    "EnvironmentHttpServer",
]
