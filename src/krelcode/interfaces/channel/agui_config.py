"""Configuration contract for the AG-UI/A2UI gateway."""

from __future__ import annotations

from krelcode.core.layout import WorkspaceLayout
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional

from .agui_utils import float_value, int_value, is_loopback


@dataclass(frozen=True)
class AGUIGatewayConfig:
    workspace: Path
    host: str = "127.0.0.1"
    port: int = 8788
    path: str = "/agui"
    access_token: str = ""
    max_body_bytes: int = 2 * 1024 * 1024
    poll_interval_seconds: float = 0.25
    batch_size: int = 500
    bindings_path: Optional[Path] = None
    identity_tenant_id: str = "local"
    include_debug: bool = False
    text_interval_seconds: float = 0.05
    progress_interval_seconds: float = 0.5
    tool_interval_seconds: float = 1.0
    usage_interval_seconds: float = 5.0
    snapshot_threshold_events: int = 200
    viewer_role_map: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    viewer_detail_map: Mapping[str, str] = field(default_factory=dict)
    default_viewer_roles: tuple[str, ...] = ("owner",)
    default_detail_level: str = "business"
    allow_client_requested_roles: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "workspace", Path(self.workspace).expanduser().resolve())
        for name in ("host", "path", "access_token", "identity_tenant_id"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.host:
            raise ValueError("AG-UI Gateway host 不能为空")
        if not 0 <= int(self.port) <= 65_535:
            raise ValueError("AG-UI Gateway port 必须在 0..65535")
        object.__setattr__(self, "port", int(self.port))
        if not self.path.startswith("/") or self.path == "/":
            raise ValueError("AG-UI Gateway path 必须以 / 开头且不能是 /")
        object.__setattr__(
            self, "path", self.path.rstrip("/"))
        object.__setattr__(
            self, "max_body_bytes", max(1_024, int(self.max_body_bytes)))
        object.__setattr__(
            self, "poll_interval_seconds",
            max(0.05, float(self.poll_interval_seconds)))
        object.__setattr__(
            self, "batch_size", max(1, min(1_000, int(self.batch_size))))
        for name in (
            "text_interval_seconds",
            "progress_interval_seconds",
            "tool_interval_seconds",
            "usage_interval_seconds",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self, "snapshot_threshold_events",
            max(1, int(self.snapshot_threshold_events)))
        object.__setattr__(
            self, "viewer_role_map",
            {str(key): tuple(values)
             for key, values in self.viewer_role_map.items()},
        )
        object.__setattr__(
            self, "viewer_detail_map",
            {str(key): str(value)
             for key, value in self.viewer_detail_map.items()},
        )
        object.__setattr__(
            self, "default_viewer_roles",
            tuple(str(item) for item in self.default_viewer_roles),
        )
        object.__setattr__(
            self, "default_detail_level", str(self.default_detail_level))
        bindings = (
            Path(self.bindings_path).expanduser()
            if self.bindings_path is not None
            else _layout(self.workspace).channel / "bindings.json"
        )
        if not bindings.is_absolute():
            bindings = self.workspace / bindings
        object.__setattr__(self, "bindings_path", bindings)
        if not is_loopback(self.host) and not self.access_token:
            raise ValueError(
                "AG-UI Gateway 监听非 loopback 地址时必须配置 access_token")

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
        *,
        workspace: Path,
        environ: Optional[Mapping[str, str]] = None,
    ) -> "AGUIGatewayConfig":
        env = os.environ if environ is None else environ
        state_path = raw.get("bindings_path")
        return cls(
            workspace=workspace,
            host=str(raw.get("host") or "127.0.0.1"),
            port=int_value(raw.get("port"), 8788),
            path=str(raw.get("path") or "/agui"),
            access_token=str(
                env.get("KRELCODE_AGUI_TOKEN")
                or raw.get("access_token")
                or ""),
            max_body_bytes=int_value(
                raw.get("max_body_bytes"), 2 * 1024 * 1024),
            poll_interval_seconds=float_value(
                raw.get("poll_interval_seconds"), 0.25),
            batch_size=int_value(raw.get("batch_size"), 500),
            bindings_path=(
                Path(str(state_path)).expanduser()
                if state_path not in (None, "") else None
            ),
            identity_tenant_id=str(raw.get("tenant_id") or "local"),
            include_debug=bool(raw.get("include_debug", False)),
            text_interval_seconds=float_value(
                raw.get("text_interval_seconds"), 0.05),
            progress_interval_seconds=float_value(
                raw.get("progress_interval_seconds"), 0.5),
            tool_interval_seconds=float_value(
                raw.get("tool_interval_seconds"), 1.0),
            usage_interval_seconds=float_value(
                raw.get("usage_interval_seconds"), 5.0),
            snapshot_threshold_events=int_value(
                raw.get("snapshot_threshold_events"), 200),
            viewer_role_map=_role_map(raw.get("viewer_role_map")),
            viewer_detail_map=_string_map(raw.get("viewer_detail_map")),
            default_viewer_roles=_strings(
                raw.get("default_viewer_roles") or ("owner",)),
            default_detail_level=str(
                raw.get("default_detail_level") or "business"),
            allow_client_requested_roles=bool(
                raw.get("allow_client_requested_roles", False)),
        )


def _role_map(value: object) -> Mapping[str, tuple[str, ...]]:
    if not isinstance(value, Mapping):
        return {}
    return {
        str(key): _strings(item)
        for key, item in value.items()
    }


def _string_map(value: object) -> Mapping[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {
        str(key): str(item)
        for key, item in value.items()
        if item not in (None, "")
    }


def _strings(value: object) -> tuple[str, ...]:
    values: object
    if isinstance(value, str):
        values = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = value
    else:
        values = ()
    return tuple(str(item) for item in values if str(item))


__all__ = ["AGUIGatewayConfig"]


def _layout(root: Path) -> WorkspaceLayout:
    return WorkspaceLayout.for_workspace(root)
