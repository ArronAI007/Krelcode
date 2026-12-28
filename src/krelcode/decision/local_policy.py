"""Local personal security policy.

The policy is a small provider-neutral value object loaded from the optional
``[personal]`` configuration table.  It can restrict tools, paths, commands,
providers and permission modes for a single local user; it has no tenant,
organization, SSO or remote control-plane concepts.
"""

from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

from krelcode.contracts.security_modes import (
    DEFAULT_PERMISSION_MODES,
    parse_permission_mode as _parse_permission_mode,
    permission_mode_rank,
)
from krelcode.contracts.tool import PermissionMode


class PolicyError(ValueError):
    """A local policy is malformed or cannot be enforced safely."""


LocalPolicyError = PolicyError


class PolicyViolation(PolicyError):
    """A requested operation is forbidden by local policy."""


def _rank(mode: PermissionMode) -> int:
    return permission_mode_rank(mode, DEFAULT_PERMISSION_MODES)


def _permission_mode(value: Any, *, field_name: str) -> PermissionMode:
    if isinstance(value, PermissionMode):
        return value
    try:
        return _parse_permission_mode(value)
    except ValueError as exc:
        raise PolicyError(
            f"personal.{field_name} 不是有效权限模式: {value!r}") from exc


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on", "enabled"}:
        return True
    if normalized in {"0", "false", "no", "off", "disabled"}:
        return False
    raise PolicyError(f"personal 布尔值无效: {value!r}")


def _as_strings(value: Any, *, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise PolicyError(f"personal.{field_name} 必须是字符串数组")
    result: list[str] = []
    for item in value:
        text = str(item).strip()
        if text:
            result.append(text)
    return tuple(dict.fromkeys(result))


def _mapping(value: Any, *, field_name: str) -> Mapping[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise PolicyError(f"personal.{field_name} 必须是 TOML table")
    return value


@dataclass(frozen=True)
class LocalPolicy:
    """Normalized, immutable personal security policy."""

    enabled: bool = False
    policy_version: str = ""
    require_agent_identity: bool = False
    require_approval_for_untrusted_external_actions: bool = False
    require_approval_for_untrusted_process_or_write: bool = False
    deny_untrusted_external_actions: bool = False
    max_permission_mode: PermissionMode = PermissionMode.DEFAULT
    allow_auto_approve: bool = False
    allow_no_sandbox: bool = False
    allow_telemetry: bool = True
    disable_plugins: bool = False
    allowed_providers: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()
    disabled_tools: tuple[str, ...] = ()
    denied_paths: tuple[str, ...] = ()
    denied_commands: tuple[str, ...] = ()
    source: str = ""
    raw_audit: Mapping[str, Any] = field(default_factory=dict, repr=False)
    raw_mcp_gateway: Mapping[str, Any] = field(
        default_factory=dict, repr=False)

    @classmethod
    def from_mapping(
        cls, value: Optional[Mapping[str, Any]], *, source: str = "",
    ) -> "LocalPolicy":
        raw = _mapping(value, field_name="")
        if not raw:
            return cls(source=source)
        enabled = _as_bool(raw.get("enabled"), bool(raw))
        if not enabled:
            return cls(
                enabled=False,
                policy_version=str(raw.get("policy_version", "") or ""),
                source=source,
            )
        max_mode_raw = raw.get("max_permission_mode", "default")
        max_mode = _permission_mode(
            max_mode_raw, field_name="max_permission_mode")
        allow_auto = _as_bool(raw.get("allow_auto_approve"), False)
        if (
            DEFAULT_PERMISSION_MODES.auto_approves_ask(max_mode)
            and not allow_auto
        ):
            max_mode = PermissionMode.DEFAULT
        audit = _mapping(raw.get("audit"), field_name="audit")
        mcp_gateway = _mapping(
            raw.get("mcp_gateway"), field_name="mcp_gateway")
        policy = cls(
            enabled=True,
            policy_version=str(
                raw.get("policy_version", "") or "").strip(),
            require_agent_identity=_as_bool(
                raw.get("require_agent_identity"), False),
            require_approval_for_untrusted_external_actions=_as_bool(
                raw.get("require_approval_for_untrusted_external_actions"),
                True,
            ),
            require_approval_for_untrusted_process_or_write=_as_bool(
                raw.get("require_approval_for_untrusted_process_or_write"),
                False,
            ),
            deny_untrusted_external_actions=_as_bool(
                raw.get("deny_untrusted_external_actions"), False),
            max_permission_mode=max_mode,
            allow_auto_approve=allow_auto,
            allow_no_sandbox=_as_bool(raw.get("allow_no_sandbox"), False),
            allow_telemetry=_as_bool(raw.get("allow_telemetry"), True),
            disable_plugins=_as_bool(raw.get("disable_plugins"), False),
            allowed_providers=_as_strings(
                raw.get("allowed_providers"),
                field_name="allowed_providers"),
            allowed_tools=_as_strings(
                raw.get("allowed_tools"), field_name="allowed_tools"),
            disabled_tools=_as_strings(
                raw.get("disabled_tools") or raw.get("denied_tools"),
                field_name="disabled_tools"),
            denied_paths=_as_strings(
                raw.get("denied_paths"), field_name="denied_paths"),
            denied_commands=_as_strings(
                raw.get("denied_commands"), field_name="denied_commands"),
            source=source,
            raw_audit=dict(audit),
            raw_mcp_gateway=dict(mcp_gateway),
        )
        policy._validate()
        return policy

    @classmethod
    def from_config(
        cls, value: Optional[Mapping[str, Any]], *, source: str = "",
    ) -> "LocalPolicy":
        return cls.from_mapping(value, source=source)

    def _validate(self) -> None:
        audit_enabled = _as_bool(self.raw_audit.get("enabled"), False)
        audit_required = _as_bool(self.raw_audit.get("required"), False)
        if audit_required and not audit_enabled:
            raise PolicyError(
                "personal.audit.required=true 时必须同时启用 audit.enabled")
        mode = str(
            self.raw_audit.get("mode", "hash-chain") or "hash-chain").lower()
        if audit_enabled and mode not in {"off", "hash-chain", "hmac"}:
            raise PolicyError(
                "personal.audit.mode 必须是 off/hash-chain/hmac")
        if audit_enabled and mode == "hmac":
            env_name = str(
                self.raw_audit.get("hmac_key_env", "") or "").strip()
            if not env_name:
                raise PolicyError(
                    "personal.audit.mode=hmac 时必须配置 hmac_key_env")

    @property
    def audit(self) -> Mapping[str, Any]:
        return self.raw_audit

    @property
    def mcp_gateway(self) -> Mapping[str, Any]:
        return self.raw_mcp_gateway

    def _tool_allowed(self, name: str) -> bool:
        if self.allowed_tools and not any(
                fnmatch.fnmatchcase(name, pattern)
                for pattern in self.allowed_tools):
            return False
        return not any(
            fnmatch.fnmatchcase(name, pattern)
            for pattern in self.disabled_tools)

    def deny_tool_reason(
        self,
        tool_call: Any,
        workspace_root: Path,
    ) -> Optional[str]:
        if not self.enabled:
            return None
        name = str(getattr(tool_call, "name", "") or "")
        if not self._tool_allowed(name):
            return f"本地策略禁止工具 {name}"
        arguments = getattr(tool_call, "arguments", {}) or {}
        raw_path = (
            arguments.get("path", arguments.get("file_path"))
            if hasattr(arguments, "get") else None
        )
        if raw_path not in (None, ""):
            try:
                root = Path(workspace_root).expanduser().resolve()
                candidate = Path(str(raw_path)).expanduser()
                if not candidate.is_absolute():
                    candidate = root / candidate
                relative = candidate.resolve(
                    strict=False).relative_to(root).as_posix()
            except (OSError, ValueError):
                relative = str(raw_path).replace(os.sep, "/")
            if any(
                fnmatch.fnmatchcase(relative, pattern)
                or fnmatch.fnmatchcase(Path(relative).name, pattern)
                for pattern in self.denied_paths
            ):
                return f"本地策略禁止路径 {relative}"
        command = (
            arguments.get("command")
            if hasattr(arguments, "get") else None
        )
        if command and any(
                fnmatch.fnmatchcase(str(command), pattern)
                or fnmatch.fnmatchcase(
                    str(command).split(None, 1)[0], pattern)
                for pattern in self.denied_commands):
            return "本地策略禁止该命令"
        return None

    def clamp_permission_mode(
        self,
        mode: PermissionMode | str,
    ) -> PermissionMode:
        requested = _permission_mode(
            mode, field_name="permission_mode")
        if not self.enabled:
            return requested
        if (
            DEFAULT_PERMISSION_MODES.auto_approves_ask(requested)
            and not self.allow_auto_approve
        ):
            requested = PermissionMode.DEFAULT
        if _rank(requested) > _rank(self.max_permission_mode):
            return self.max_permission_mode
        return requested

    def validate_cli(self, args: Any) -> None:
        if not self.enabled:
            return
        if getattr(args, "no_sandbox", False) and not self.allow_no_sandbox:
            raise PolicyViolation(
                "本地策略禁止 --no-sandbox")
        if getattr(args, "auto_approve", False) and not self.allow_auto_approve:
            raise PolicyViolation(
                "本地策略禁止 --auto-approve")
        requested = getattr(args, "permission_mode", None)
        if requested:
            mode = _permission_mode(
                requested, field_name="permission_mode")
            if _rank(mode) > _rank(self.max_permission_mode):
                raise PolicyViolation(
                    "本地策略不允许权限模式 "
                    f"{mode.value}（上限 {self.max_permission_mode.value}）")

    def validate_provider(self, provider: str) -> None:
        if (
            self.enabled
            and self.allowed_providers
            and provider not in self.allowed_providers
        ):
            raise PolicyViolation(
                f"本地策略不允许 Provider {provider}；允许: "
                + ", ".join(self.allowed_providers))

    def audit_metadata(self) -> dict[str, Any]:
        return {
            "policy_version": self.policy_version,
            "max_permission_mode": self.max_permission_mode.value,
            "allow_auto_approve": self.allow_auto_approve,
            "allow_no_sandbox": self.allow_no_sandbox,
            "allow_telemetry": self.allow_telemetry,
            "source": self.source,
            "mcp_gateway": dict(self.raw_mcp_gateway),
        }


def effective_permission_mode(
    requested: PermissionMode | str,
    policy: Optional[LocalPolicy],
) -> PermissionMode:
    mode = PermissionMode(requested)
    return policy.clamp_permission_mode(mode) if policy is not None else mode


def load_local_policy(
    config: Optional[Mapping[str, Any]] = None,
    *,
    config_bundle: Any = None,
    source: str = "",
) -> LocalPolicy:
    """Load the optional ``[personal]`` policy table for the local user."""
    del config_bundle
    raw = None
    if isinstance(config, Mapping):
        section = config.get("personal")
        if isinstance(section, Mapping):
            raw = section
    return LocalPolicy.from_mapping(
        raw, source=source or "personal")
