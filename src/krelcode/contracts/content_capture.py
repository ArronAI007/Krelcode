"""Field-scoped content capture for observability and audit records."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping


CONTENT_PROFILES = frozenset({
    "local-debug",
    "local-default",
    "enterprise",
    "custom",
})

_PROFILE_DEFAULTS: dict[str, dict[str, bool]] = {
    "local-debug": {
        "capture_prompt": True,
        "capture_model_output": True,
        "capture_tool_arguments": True,
        "capture_tool_results": True,
        "capture_memory": True,
        "capture_paths": True,
    },
    "local-default": {
        "capture_prompt": False,
        "capture_model_output": False,
        "capture_tool_arguments": False,
        "capture_tool_results": False,
        "capture_memory": False,
        "capture_paths": False,
    },
    "enterprise": {
        "capture_prompt": False,
        "capture_model_output": False,
        "capture_tool_arguments": False,
        "capture_tool_results": False,
        "capture_memory": False,
        "capture_paths": False,
    },
    "custom": {
        "capture_prompt": False,
        "capture_model_output": False,
        "capture_tool_arguments": False,
        "capture_tool_results": False,
        "capture_memory": False,
        "capture_paths": False,
    },
}


@dataclass(frozen=True)
class ContentCapturePolicy:
    """Explicit, per-field opt-in for potentially sensitive content."""

    profile: str = "local-debug"
    capture_prompt: bool = True
    capture_model_output: bool = True
    capture_tool_arguments: bool = True
    capture_tool_results: bool = True
    capture_memory: bool = True
    capture_paths: bool = True

    def __post_init__(self) -> None:
        profile = str(self.profile or "custom").strip().lower()
        if profile == "local":
            profile = "local-default"
        if profile not in CONTENT_PROFILES:
            raise ValueError(
                "content capture profile 必须是 "
                "local-debug/local-default/enterprise/custom")
        object.__setattr__(self, "profile", profile)
        for name in (
            "capture_prompt",
            "capture_model_output",
            "capture_tool_arguments",
            "capture_tool_results",
            "capture_memory",
            "capture_paths",
        ):
            object.__setattr__(self, name, bool(getattr(self, name)))

    @classmethod
    def profile_defaults(
        cls,
        profile: str = "local-debug",
    ) -> "ContentCapturePolicy":
        selected = str(profile or "local-debug").strip().lower()
        if selected == "local":
            selected = "local-default"
        defaults = _PROFILE_DEFAULTS.get(selected)
        if defaults is None:
            raise ValueError(f"未知 content capture profile: {profile}")
        return cls(profile=selected, **defaults)

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
        *,
        default_profile: str = "local-debug",
        legacy_enabled: bool | None = None,
    ) -> "ContentCapturePolicy":
        profile = str(
            raw.get("content_profile")
            or raw.get("capture_profile")
            or raw.get("environment")
            or default_profile
        ).strip().lower()
        if profile == "local":
            profile = "local-default"
        defaults = _PROFILE_DEFAULTS.get(profile)
        if defaults is None:
            profile = "custom"
            defaults = _PROFILE_DEFAULTS["custom"]
        values = dict(defaults)
        for name in values:
            if name in raw:
                values[name] = _as_bool(raw[name], values[name])
        if legacy_enabled is False:
            values = {name: False for name in values}
            if profile != "local-default":
                profile = "custom"
        return cls(profile=profile, **values)

    def allows(self, field: str) -> bool:
        normalized = str(field or "").strip().lower()
        if not normalized:
            return True
        attribute = "capture_" + normalized
        value = getattr(self, attribute, None)
        return True if value is None else bool(value)

    def disabled(self) -> "ContentCapturePolicy":
        return ContentCapturePolicy.from_mapping(
            {
                "content_profile": "custom",
                "capture_prompt": False,
                "capture_model_output": False,
                "capture_tool_arguments": False,
                "capture_tool_results": False,
                "capture_memory": False,
                "capture_paths": False,
            },
            default_profile="custom",
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "profile": self.profile,
            "capture_prompt": self.capture_prompt,
            "capture_model_output": self.capture_model_output,
            "capture_tool_arguments": self.capture_tool_arguments,
            "capture_tool_results": self.capture_tool_results,
            "capture_memory": self.capture_memory,
            "capture_paths": self.capture_paths,
        }


def capture_policy_from_section(
    raw: Mapping[str, object] | None,
    *,
    default_profile: str = "local-debug",
    legacy_enabled: bool | None = None,
) -> ContentCapturePolicy:
    """Read a flat policy or a nested ``content_capture`` table."""

    section = raw if isinstance(raw, Mapping) else {}
    nested = section.get("content_capture")
    selected = dict(section)
    if isinstance(nested, Mapping):
        selected.update(nested)
    return ContentCapturePolicy.from_mapping(
        selected,
        default_profile=default_profile,
        legacy_enabled=legacy_enabled,
    )


def _as_bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on", "enabled"}:
        return True
    if normalized in {"0", "false", "no", "off", "disabled"}:
        return False
    return default


__all__ = [
    "CONTENT_PROFILES",
    "ContentCapturePolicy",
    "capture_policy_from_section",
]
