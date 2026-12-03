"""Production Feishu webhook gateway with durable task-event delivery."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Mapping, Optional

from ..contracts.channel import (
    ChannelCapabilities,
    ChannelInputEvent,
    ChannelInputKind,
    ChannelNormalizedInput,
    ChannelPolicy,
    ChannelThreadRef,
)
from krelcode.contracts.identity import RuntimeIdentity
from .bindings import LocalChannelBindingStore
from .feishu import (
    FEISHU_CHANNEL_ID,
    FeishuChannelConnector,
    FeishuConnectorConfig,
)
from .feishu_crypto import decrypt_feishu_payload, verify_feishu_signature
from .feishu_gateway_state import FeishuGatewayStateStore
from .feishu_task_pump import FeishuTaskEventPort, FeishuTaskEventPump
from .identity import ChannelIdentityRule, StaticChannelIdentityResolver
from .input import ChannelInputNormalizer
from .render import ChannelEventRenderer
from .service import ChannelService

DEFAULT_EVENT_PATH = "/channels/feishu/events"
DEFAULT_MAX_BODY_BYTES = 2 * 1024 * 1024


class FeishuGatewayError(RuntimeError):
    pass


class FeishuSignatureError(PermissionError):
    pass


class FeishuAccessDenied(PermissionError):
    pass


@dataclass(frozen=True)
class FeishuGatewayConfig:
    connector: FeishuConnectorConfig
    workspace: Path
    host: str = "127.0.0.1"
    port: int = 8787
    path: str = DEFAULT_EVENT_PATH
    encrypt_key: str = ""
    require_signature: bool = True
    signature_max_age_seconds: float = 300.0
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    allowed_user_ids: tuple[str, ...] = ()
    allowed_chat_ids: tuple[str, ...] = ()
    allowed_tenant_ids: tuple[str, ...] = ()
    allow_all_users: bool = False
    identity_tenant_id: str = ""
    identity_rules: Mapping[
        str, tuple[str, str, tuple[str, ...]]] = field(default_factory=dict)
    bindings_path: Optional[Path] = None
    state_path: Optional[Path] = None
    poll_interval_seconds: float = 0.5
    batch_size: int = 500
    retry_delays: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "workspace", Path(self.workspace).expanduser().resolve())
        for name in ("host", "path", "encrypt_key", "identity_tenant_id"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.host:
            raise ValueError("Feishu Gateway host 不能为空")
        if not 0 <= int(self.port) <= 65_535:
            raise ValueError("Feishu Gateway port 必须在 0..65535")
        object.__setattr__(self, "port", int(self.port))
        if not self.path.startswith("/"):
            object.__setattr__(self, "path", "/" + self.path)
        object.__setattr__(
            self, "signature_max_age_seconds",
            max(0.0, float(self.signature_max_age_seconds)))
        object.__setattr__(
            self, "max_body_bytes", max(1_024, int(self.max_body_bytes)))
        for name in (
            "allowed_user_ids",
            "allowed_chat_ids",
            "allowed_tenant_ids",
        ):
            object.__setattr__(
                self,
                name,
                tuple(
                    str(item).strip()
                    for item in getattr(self, name)
                    if str(item).strip()),
            )
        object.__setattr__(
            self, "allow_all_users", bool(self.allow_all_users))
        object.__setattr__(
            self, "require_signature",
            bool(self.require_signature or self.encrypt_key))
        if not self.connector.verification_token and not self.encrypt_key:
            raise ValueError(
                "Feishu Gateway 需要 verification_token 或 encrypt_key")
        if self.require_signature and not self.encrypt_key:
            raise ValueError(
                "启用 Feishu 签名校验时必须配置 encrypt_key")
        default_root = self.workspace / ".krelcode" / "channel"
        bindings_path = (
            Path(self.bindings_path).expanduser()
            if self.bindings_path is not None
            else default_root / "bindings.json"
        )
        state_path = (
            Path(self.state_path).expanduser()
            if self.state_path is not None
            else default_root / "feishu-gateway-state.json"
        )
        if not bindings_path.is_absolute():
            bindings_path = self.workspace / bindings_path
        if not state_path.is_absolute():
            state_path = self.workspace / state_path
        object.__setattr__(
            self,
            "bindings_path",
            bindings_path,
        )
        object.__setattr__(
            self,
            "state_path",
            state_path,
        )
        object.__setattr__(
            self, "poll_interval_seconds",
            max(0.05, float(self.poll_interval_seconds)))
        object.__setattr__(
            self, "batch_size", max(1, min(1_000, int(self.batch_size))))
        object.__setattr__(
            self, "retry_delays",
            tuple(max(0.05, float(item)) for item in self.retry_delays),
        )
        object.__setattr__(
            self, "identity_rules", dict(self.identity_rules))
        if not self.allow_all_users and not (
                self.allowed_user_ids or self.allowed_chat_ids):
            raise ValueError(
                "Feishu Gateway 需要 allowed_user_ids/allowed_chat_ids，"
                "或显式设置 allow_all_users=true")

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
        *,
        workspace: Path,
        environ: Optional[Mapping[str, str]] = None,
    ) -> "FeishuGatewayConfig":
        env = os.environ if environ is None else environ
        connector = FeishuConnectorConfig(
            app_id=_env_or_raw(
                env, "KRELCODE_FEISHU_APP_ID",
                raw.get("app_id")),
            app_secret=_env_or_raw(
                env, "KRELCODE_FEISHU_APP_SECRET",
                raw.get("app_secret")),
            verification_token=_env_or_raw(
                env, "KRELCODE_FEISHU_VERIFICATION_TOKEN",
                raw.get("verification_token")),
            base_url=str(raw.get("base_url") or "https://open.feishu.cn"),
            receive_id_type=str(raw.get("receive_id_type") or "chat_id"),
            timeout_seconds=_float(raw.get("timeout_seconds"), 15.0),
            allow_group_mentions=bool(
                raw.get("allow_group_mentions", True)),
        )
        encrypt_key = _env_or_raw(
            env, "KRELCODE_FEISHU_ENCRYPT_KEY", raw.get("encrypt_key"))
        rules: dict[str, tuple[str, str, tuple[str, ...]]] = {}
        raw_rules = raw.get("identity_rules")
        if isinstance(raw_rules, Mapping):
            for external_id, value in raw_rules.items():
                if not isinstance(value, Mapping):
                    continue
                rules[str(external_id)] = (
                    str(value.get("principal_id") or external_id),
                    str(value.get("tenant_id") or ""),
                    _strings(value.get("scopes")),
                )
        return cls(
            connector=connector,
            workspace=workspace,
            host=str(raw.get("host") or "127.0.0.1"),
            port=_int(raw.get("port"), 8787),
            path=str(raw.get("path") or DEFAULT_EVENT_PATH),
            encrypt_key=encrypt_key,
            require_signature=bool(
                raw.get("require_signature", bool(encrypt_key))),
            signature_max_age_seconds=_float(
                raw.get("signature_max_age_seconds"), 300.0),
            max_body_bytes=_int(
                raw.get("max_body_bytes"), DEFAULT_MAX_BODY_BYTES),
            allowed_user_ids=_strings(raw.get("allowed_user_ids")),
            allowed_chat_ids=_strings(raw.get("allowed_chat_ids")),
            allowed_tenant_ids=_strings(raw.get("allowed_tenant_ids")),
            allow_all_users=bool(raw.get("allow_all_users", False)),
            identity_tenant_id=str(raw.get("tenant_id") or ""),
            identity_rules=rules,
            bindings_path=_optional_path(raw.get("bindings_path")),
            state_path=_optional_path(raw.get("state_path")),
            poll_interval_seconds=_float(
                raw.get("poll_interval_seconds"), 0.5),
            batch_size=_int(raw.get("batch_size"), 500),
            retry_delays=_delays(raw.get("retry_delays")),
        )


@dataclass(frozen=True)
class GatewayInputOutcome:
    normalized: Optional[ChannelNormalizedInput] = None
    duplicate: bool = False


@dataclass(frozen=True)
class WebhookResponse:
    status: int
    payload: Mapping[str, object]


class FeishuAccessPolicy:
    def __init__(self, config: FeishuGatewayConfig) -> None:
        self.config = config

    def require(self, event: ChannelInputEvent) -> None:
        if self.config.allow_all_users:
            return
        tenant_id = event.sender.tenant_id
        if (
            self.config.allowed_tenant_ids
            and tenant_id not in self.config.allowed_tenant_ids
        ):
            raise FeishuAccessDenied("Feishu tenant 不在允许列表")
        if (
            self.config.allowed_user_ids
            and event.sender.external_user_id
            not in self.config.allowed_user_ids
        ):
            raise FeishuAccessDenied("Feishu user 不在允许列表")
        if (
            self.config.allowed_chat_ids
            and event.thread.thread_id not in self.config.allowed_chat_ids
        ):
            raise FeishuAccessDenied("Feishu chat 不在允许列表")


class FeishuGatewayInputService:
    """Apply access, pending-input and idempotency rules before ChannelService."""

    def __init__(
        self,
        service: ChannelService,
        *,
        state: FeishuGatewayStateStore,
        access: FeishuAccessPolicy,
        wake: Callable[[], None],
    ) -> None:
        self.service = service
        self.state = state
        self.access = access
        self.wake = wake
        self._inflight: set[str] = set()

    async def handle_input(
        self,
        event: ChannelInputEvent,
        *,
        capabilities: Optional[ChannelCapabilities] = None,
    ) -> GatewayInputOutcome:
        self.access.require(event)
        if event.event_id in self._inflight:
            return GatewayInputOutcome(duplicate=True)
        if _processed(self.service.bindings, event.event_id):
            return GatewayInputOutcome(duplicate=True)
        self._inflight.add(event.event_id)
        try:
            value = event
            if ChannelInputKind(event.kind) is ChannelInputKind.MESSAGE:
                pending = self.state.pending_user_input(
                    event.thread.key)
                if pending is not None:
                    value = replace(
                        event,
                        kind=ChannelInputKind.USER_INPUT,
                        request_id=pending.request_id,
                        metadata={
                            **dict(event.metadata),
                            "pending_user_input": True,
                            "action": "submit",
                        },
                    )
            try:
                normalized = await self.service.handle_input(
                    value,
                    capabilities=capabilities,
                )
            except ValueError as exc:
                if "重复 Channel 事件" in str(exc):
                    return GatewayInputOutcome(duplicate=True)
                raise
            if (
                ChannelInputKind(value.kind)
                is ChannelInputKind.USER_INPUT
                and value.request_id
            ):
                self.state.remove_pending_user_input(
                    value.thread.key, value.request_id)
            return GatewayInputOutcome(normalized=normalized)
        finally:
            self._inflight.discard(event.event_id)
            self.wake()


class FeishuGateway:
    def __init__(
        self,
        *,
        config: FeishuGatewayConfig,
        connector: FeishuChannelConnector,
        service: ChannelService,
        bindings: LocalChannelBindingStore,
        tasks: FeishuTaskEventPort,
        state: FeishuGatewayStateStore,
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.config = config
        self.connector = connector
        self.service = service
        self.bindings = bindings
        self.tasks = tasks
        self.state = state
        self.log = log or (lambda _text: None)
        self.pump = FeishuTaskEventPump(
            bindings=bindings,
            tasks=tasks,
            service=service,
            delivery=connector,
            state=state,
            channel_id=FEISHU_CHANNEL_ID,
            poll_interval_seconds=config.poll_interval_seconds,
            batch_size=config.batch_size,
            retry_delays=config.retry_delays,
            log=self.log,
        )
        self.input_service = FeishuGatewayInputService(
            service,
            state=state,
            access=FeishuAccessPolicy(config),
            wake=self.pump.wake,
        )
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._started = False

    @property
    def bound_port(self) -> int:
        if self._server is None:
            return self.config.port
        return int(self._server.server_address[1])

    async def start(self) -> None:
        if self._started:
            return
        self._loop = asyncio.get_running_loop()
        await self.pump.start()
        try:
            server = ThreadingHTTPServer(
                (self.config.host, self.config.port),
                _make_handler(self),
            )
        except Exception:
            await self.pump.stop()
            self._loop = None
            raise
        server.daemon_threads = True
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever,
            name="feishu-gateway-http",
            daemon=True,
        )
        self._thread.start()
        self._started = True
        self.log(
            f"[feishu:gateway] listening on "
            f"http://{self.config.host}:{self.bound_port}{self.config.path}")

    async def stop(self) -> None:
        if not self._started:
            return
        await self.pump.stop()
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        self._loop = None
        self._started = False
        if server is not None:
            await asyncio.to_thread(server.shutdown)
            server.server_close()
        if thread is not None and thread.is_alive():
            await asyncio.to_thread(thread.join, 5.0)

    async def run_forever(self) -> None:
        await self.start()
        try:
            await asyncio.Event().wait()
        finally:
            await self.stop()

    def submit_webhook(
        self,
        body: bytes,
        headers: Mapping[str, str],
    ) -> WebhookResponse:
        loop = self._loop
        if loop is None or not loop.is_running():
            raise FeishuGatewayError("Feishu Gateway 尚未启动")
        future = asyncio.run_coroutine_threadsafe(
            self.handle_webhook(body, headers),
            loop,
        )
        try:
            return future.result(timeout=30.0)
        except TimeoutError as exc:
            future.cancel()
            raise FeishuGatewayError("Feishu callback 处理超时") from exc

    async def handle_webhook(
        self,
        body: bytes,
        headers: Mapping[str, str],
    ) -> WebhookResponse:
        if len(body) > self.config.max_body_bytes:
            return WebhookResponse(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"code": "body_too_large"},
            )
        try:
            self._verify_signature(body, headers)
            payload = _decode_json(body)
            encrypted = str(payload.get("encrypt") or "")
            if encrypted:
                if not self.config.encrypt_key:
                    raise FeishuSignatureError(
                        "收到加密回调但未配置 encrypt_key")
                payload = decrypt_feishu_payload(
                    encrypted,
                    encrypt_key=self.config.encrypt_key,
                )
            parsed = self.connector.parse_callback(payload)
            await self.connector.receive_callback(
                payload, self.input_service)
        except FeishuSignatureError as exc:
            return WebhookResponse(
                HTTPStatus.UNAUTHORIZED, {"code": "invalid_signature",
                                          "error": str(exc)})
        except FeishuAccessDenied as exc:
            return WebhookResponse(
                HTTPStatus.FORBIDDEN, {"code": "access_denied",
                                      "error": str(exc)})
        except PermissionError as exc:
            return WebhookResponse(
                HTTPStatus.UNAUTHORIZED, {"code": "permission_denied",
                                          "error": str(exc)})
        except (ValueError, json.JSONDecodeError) as exc:
            return WebhookResponse(
                HTTPStatus.BAD_REQUEST, {"code": "invalid_callback",
                                         "error": str(exc)})
        except Exception as exc:
            self.log(
                f"[feishu:gateway] callback failed: "
                f"{type(exc).__name__}: {exc}")
            return WebhookResponse(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"code": "internal_error"},
            )
        if parsed.challenge:
            return WebhookResponse(HTTPStatus.OK, parsed.response)
        return WebhookResponse(
            HTTPStatus.OK, {"code": 0, **dict(parsed.response)})

    def health(self) -> Mapping[str, object]:
        return {
            "status": "ok" if self._started else "stopped",
            "channel": FEISHU_CHANNEL_ID,
            "path": self.config.path,
            "active_pumps": self.pump.active_count,
        }

    def _verify_signature(
        self,
        body: bytes,
        headers: Mapping[str, str],
    ) -> None:
        lower = {str(key).lower(): str(value) for key, value in headers.items()}
        signature = _header(
            lower, "x-lark-signature", "x-feishu-signature")
        timestamp = _header(
            lower, "x-lark-request-timestamp",
            "x-feishu-request-timestamp")
        nonce = _header(
            lower, "x-lark-request-nonce", "x-feishu-request-nonce")
        if not self.config.require_signature:
            return
        if not signature or not timestamp or not nonce:
            raise FeishuSignatureError("缺少 Feishu 签名请求头")
        max_age = self.config.signature_max_age_seconds
        if max_age > 0:
            try:
                signed_at = float(timestamp)
            except ValueError as exc:
                raise FeishuSignatureError(
                    "Feishu 签名时间戳无效") from exc
            if abs(time.time() - signed_at) > max_age:
                raise FeishuSignatureError("Feishu 签名已过期")
        if not verify_feishu_signature(
            timestamp=timestamp,
            nonce=nonce,
            encrypt_key=self.config.encrypt_key,
            body=body,
            signature=signature,
        ):
            raise FeishuSignatureError("Feishu 签名不匹配")


def build_feishu_gateway(
    config: FeishuGatewayConfig,
    tasks: FeishuTaskEventPort,
    *,
    connector: Optional[FeishuChannelConnector] = None,
    log: Optional[Callable[[str], None]] = None,
) -> FeishuGateway:
    bindings = LocalChannelBindingStore(
        config.bindings_path or (
            config.workspace
            / ".krelcode" / "channel" / "bindings.json"))
    state = FeishuGatewayStateStore(
        config.state_path or (
            config.workspace
            / ".krelcode" / "channel" / "feishu-gateway-state.json"))
    resolver = StaticChannelIdentityResolver(
        _identity_rules(config),
        fallback_template=RuntimeIdentity(
            principal_id="feishu-user",
            tenant_id=config.identity_tenant_id or "feishu",
            auth_method="channel",
        ),
    )
    service = ChannelService(
        identity_resolver=resolver,
        bindings=bindings,
        tasks=tasks,
        normalizer=ChannelInputNormalizer(ChannelPolicy(
            max_input_chars=20_000,
            max_output_chars=8_000,
        )),
        renderer=ChannelEventRenderer(),
        policy=ChannelPolicy(
            max_input_chars=20_000,
            max_output_chars=8_000,
        ),
    )
    return FeishuGateway(
        config=config,
        connector=connector or FeishuChannelConnector(config.connector),
        service=service,
        bindings=bindings,
        tasks=tasks,
        state=state,
        log=log,
    )


def _make_handler(
    gateway: FeishuGateway,
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "KrelcodeFeishuGateway/1"

        def do_GET(self) -> None:
            if self.path.split("?", 1)[0] != "/healthz":
                self._send(HTTPStatus.NOT_FOUND, {"code": "not_found"})
                return
            self._send(HTTPStatus.OK, gateway.health())

        def do_POST(self) -> None:
            if self.path.split("?", 1)[0] != gateway.config.path:
                self._send(HTTPStatus.NOT_FOUND, {"code": "not_found"})
                return
            length_text = self.headers.get("Content-Length", "")
            try:
                length = int(length_text)
            except ValueError:
                self._send(
                    HTTPStatus.LENGTH_REQUIRED,
                    {"code": "content_length_required"},
                )
                return
            if length > gateway.config.max_body_bytes:
                self._send(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"code": "body_too_large"},
                )
                return
            body = self.rfile.read(max(0, length))
            headers = {
                str(key): str(value)
                for key, value in self.headers.items()
            }
            try:
                response = gateway.submit_webhook(body, headers)
            except FeishuGatewayError as exc:
                response = WebhookResponse(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"code": "gateway_unavailable", "error": str(exc)},
                )
            self._send(response.status, response.payload)

        def _send(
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
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *args: object) -> None:
            del args

    return Handler


def _identity_rules(
    config: FeishuGatewayConfig,
) -> dict[
    tuple[str, str],
    ChannelIdentityRule,
]:
    return {
        (FEISHU_CHANNEL_ID, external_id): ChannelIdentityRule(
            platform_principal_id=principal_id,
            tenant_id=tenant_id or config.identity_tenant_id or "feishu",
            scopes=scopes,
        )
        for external_id, (
            principal_id,
            tenant_id,
            scopes,
        ) in config.identity_rules.items()
    }


def _processed(bindings: object, event_id: str) -> bool:
    processed = getattr(bindings, "processed", None)
    return bool(processed(event_id)) if callable(processed) else False


def _decode_json(body: bytes) -> Mapping[str, object]:
    if not body:
        raise ValueError("Feishu callback body 为空")
    try:
        value = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Feishu callback 不是有效 JSON") from exc
    if not isinstance(value, Mapping):
        raise ValueError("Feishu callback 必须是 JSON object")
    return value


def _header(headers: Mapping[str, str], *names: str) -> str:
    for name in names:
        value = headers.get(name)
        if value is not None:
            return str(value).strip()
    return ""


def _env_or_raw(
    environ: Mapping[str, str],
    name: str,
    fallback: object,
) -> str:
    return str(environ.get(name) or fallback or "")


def _strings(value: object) -> tuple[str, ...]:
    values: object
    if isinstance(value, str):
        values = (value,)
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        values = ()
    return tuple(str(item).strip() for item in values if str(item).strip())


def _int(value: object, default: int) -> int:
    try:
        return int(str(value)) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _float(value: object, default: float) -> float:
    try:
        return float(str(value)) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _optional_path(value: object) -> Optional[Path]:
    text = str(value or "").strip()
    return Path(text).expanduser() if text else None


def _delays(value: object) -> tuple[float, ...]:
    values = _strings(value)
    if not values:
        return (1.0, 2.0, 5.0, 10.0, 30.0)
    try:
        return tuple(float(item) for item in values)
    except ValueError:
        return (1.0, 2.0, 5.0, 10.0, 30.0)


__all__ = [
    "DEFAULT_EVENT_PATH",
    "FeishuAccessDenied",
    "FeishuGateway",
    "FeishuGatewayConfig",
    "FeishuGatewayError",
    "FeishuSignatureError",
    "GatewayInputOutcome",
    "WebhookResponse",
    "build_feishu_gateway",
]
