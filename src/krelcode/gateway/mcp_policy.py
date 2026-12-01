"""Deterministic parameter policy for MCP tool calls."""

from __future__ import annotations

import fnmatch
import os
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from krelcode.contracts.gateway import MCPGatewayRequest


_HIGH_RISK_PATTERNS = (
    "*delete*",
    "*deploy*",
    "*publish*",
    "*execute*",
    "*write*",
    "*update*",
    "*remove*",
    "*transfer*",
)


@dataclass(frozen=True)
class MCPParameterPolicy:
    workspace_root: Path
    allowed_tools: tuple[str, ...] = ()
    denied_tools: tuple[str, ...] = ()
    allowed_paths: tuple[str, ...] = ()
    denied_paths: tuple[str, ...] = ()
    network_allowed: bool = False
    allowed_domains: tuple[str, ...] = ()
    metadata: Mapping[str, object] = MappingProxyType({})

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "workspace_root", Path(self.workspace_root).resolve())
        for name in (
            "allowed_tools",
            "denied_tools",
            "allowed_paths",
            "denied_paths",
            "allowed_domains",
        ):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip()
                    for item in getattr(self, name)
                    if str(item).strip()
                )),
            )
        object.__setattr__(
            self, "network_allowed", bool(self.network_allowed))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object] | None,
        *,
        workspace_root: Path,
        fallback_allowed_tools: Sequence[str] = (),
        fallback_denied_paths: Sequence[str] = (),
    ) -> "MCPParameterPolicy":
        value = dict(raw or {})
        allowed = (
            _strings(value.get("allowed_tools"))
            if "allowed_tools" in value
            else _strings(fallback_allowed_tools)
        )
        denied_paths = (
            _strings(value.get("denied_paths"))
            if "denied_paths" in value
            else _strings(fallback_denied_paths)
        )
        return cls(
            workspace_root=Path(workspace_root),
            allowed_tools=allowed,
            denied_tools=_strings(value.get("denied_tools")),
            allowed_paths=_strings(value.get("allowed_paths")),
            denied_paths=denied_paths,
            network_allowed=bool(value.get("network_allowed", False)),
            allowed_domains=_strings(value.get("allowed_domains")),
            metadata={
                key: item for key, item in value.items()
                if key not in {
                    "allowed_tools", "denied_tools", "allowed_paths",
                    "denied_paths", "network_allowed", "allowed_domains",
                }
            },
        )

    def rejection_reason(self, request: MCPGatewayRequest) -> str:
        names = (
            request.tool,
            request.remote_tool,
            f"{request.server}:{request.remote_tool or request.tool}",
        )
        if any(_matches(name, self.denied_tools) for name in names):
            return "MCP 参数策略禁止高风险工具"
        if (
            any(_matches(name, _HIGH_RISK_PATTERNS) for name in names)
            and not any(_matches(name, self.allowed_tools) for name in names)
        ):
            return "MCP 参数策略禁止未显式授权的高风险工具"
        if not any(_matches(name, self.allowed_tools) for name in names):
            return "MCP 工具未显式列入企业参数策略 allowlist"
        paths, urls = _parameter_targets(dict(request.arguments))
        for raw in paths:
            reason = self._path_reason(raw)
            if reason:
                return reason
        for raw in urls:
            reason = self._network_reason(raw)
            if reason:
                return reason
        return ""

    def _path_reason(self, raw: str) -> str:
        try:
            candidate = Path(os.path.expandvars(raw)).expanduser()
            if not candidate.is_absolute():
                candidate = self.workspace_root / candidate
            resolved = candidate.resolve(strict=False)
            relative = resolved.relative_to(self.workspace_root).as_posix()
        except (OSError, ValueError):
            return f"MCP 参数路径越出 workspace: {raw}"
        if any(
            fnmatch.fnmatchcase(relative, pattern)
            or fnmatch.fnmatchcase(resolved.as_posix(), pattern)
            or fnmatch.fnmatchcase(resolved.name, pattern)
            for pattern in self.denied_paths
        ):
            return f"MCP 参数策略禁止路径: {relative}"
        if self.allowed_paths and not any(
            fnmatch.fnmatchcase(relative, pattern)
            or fnmatch.fnmatchcase(resolved.as_posix(), pattern)
            for pattern in self.allowed_paths
        ):
            return f"MCP 参数路径不在 allowlist: {relative}"
        return ""

    def _network_reason(self, raw: str) -> str:
        if not self.network_allowed:
            return "MCP 参数策略禁止网络目标"
        parsed = urllib.parse.urlparse(raw)
        hostname = str(parsed.hostname or "").lower().rstrip(".")
        if not hostname:
            return "MCP 网络参数缺少合法 hostname"
        if not self.allowed_domains or not any(
            _domain_matches(hostname, item)
            for item in self.allowed_domains
        ):
            return f"MCP 网络目标不在 allowlist: {hostname}"
        return ""


def _parameter_targets(arguments: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    paths: set[str] = set()
    urls: set[str] = set()

    def visit(value: object, key: str) -> None:
        if isinstance(value, Mapping):
            for child_key, child in value.items():
                visit(child, str(child_key))
            return
        if isinstance(value, (list, tuple, set, frozenset)):
            for child in value:
                visit(child, key)
            return
        if not isinstance(value, str) or not value.strip():
            return
        parsed = urllib.parse.urlparse(value)
        if parsed.scheme in {"http", "https"} and parsed.hostname:
            urls.add(value)
            return
        lowered = key.casefold()
        if (
            lowered in {
                "path", "file_path", "cwd", "working_directory",
                "workspace_root", "root",
            }
            or lowered.endswith("_path")
            or lowered.endswith("_paths")
        ):
            paths.add(value)

    visit(arguments, "")
    return paths, urls


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Sequence) and not isinstance(
            value, (bytes, bytearray, str)):
        return tuple(str(item) for item in value if str(item).strip())
    return ()


def _matches(value: str, patterns: Sequence[str]) -> bool:
    return bool(value) and any(
        fnmatch.fnmatchcase(value.casefold(), pattern.casefold())
        for pattern in patterns
    )


def _domain_matches(domain: str, pattern: str) -> bool:
    normalized = str(pattern or "").strip().lower().rstrip(".")
    if normalized.startswith("*."):
        suffix = normalized[2:]
        return domain == suffix or domain.endswith("." + suffix)
    return domain == normalized


__all__ = ["MCPParameterPolicy"]
