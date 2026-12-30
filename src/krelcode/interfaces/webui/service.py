"""CLI lifecycle-managed localhost Web UI."""

from __future__ import annotations

import argparse
import ipaddress
import secrets
import sys
import threading
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Optional, TypedDict

from .server import DashboardHTTPServer
from .store import DashboardStore
from krelcode.observability.metrics import SLOThresholds, thresholds_from_mapping
from krelcode.observability.settings import SLOConfig, TokenBudgetConfig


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
        return cls(
            enabled=enabled,
            host=str(raw.get("host") or "127.0.0.1"),
            port=_bounded_int(raw.get("port"), 8765, 0, 65_535),
            open_browser=bool(raw.get("open_browser", False)),
            port_scan=_bounded_int(raw.get("port_scan"), 10, 1, 100),
            failure_bundle_keys=_str_tuple(raw.get("failure_bundle_keys")),
            slo_thresholds=slo_config.thresholds,
            slo_config=slo_config,
            token_budget_config=token_budget_config,
        )


class _ServerKwargs(TypedDict, total=False):
    """``DashboardHTTPServer`` 的可选注入项（None/空值不传）。"""

    control: object
    live_status: object
    failure_bundle_keys: tuple[str, ...]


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
