"""Configuration for the local observability recorder."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from typing import Mapping

from ..contracts.content_capture import (
    ContentCapturePolicy,
    capture_policy_from_section,
)
from .retention import TraceRetentionPolicy


@dataclass(frozen=True)
class ObservabilityOptions:
    enabled: bool = True
    queue_size: int = 4_096
    max_string_chars: int = 4_000
    max_collection_items: int = 100
    include_text_previews: bool = True
    capture_policy: ContentCapturePolicy = field(
        default_factory=lambda: ContentCapturePolicy.profile_defaults(
            "local-debug"))
    sample_rate: float = 1.0
    debug_sample_rate: float = 0.0
    tail_buffer_events: int = 128
    long_tail_sequence_threshold: int = 200
    keep_high_risk: bool = True

    @classmethod
    def from_args_and_config(
        cls,
        args: argparse.Namespace,
        config: Mapping[str, object],
    ) -> "ObservabilityOptions":
        section = config.get("observability")
        raw = section if isinstance(section, Mapping) else {}
        explicit = getattr(args, "observability", None)
        enabled = bool(raw.get("enabled", True)) if explicit is None else bool(explicit)
        legacy_previews = (
            None if "include_text_previews" not in raw
            else bool(raw.get("include_text_previews"))
        )
        return cls(
            enabled=enabled,
            queue_size=_bounded_int(raw.get("queue_size"), 4_096, 64, 65_536),
            max_string_chars=_bounded_int(
                raw.get("max_string_chars"), 4_000, 128, 100_000),
            max_collection_items=_bounded_int(
                raw.get("max_collection_items"), 100, 1, 1_000),
            include_text_previews=bool(
                raw.get("include_text_previews", True)),
            capture_policy=capture_policy_from_section(
                raw,
                default_profile="local-debug",
                legacy_enabled=legacy_previews,
            ),
            sample_rate=_bounded_float(
                raw.get("sample_rate"), 1.0, 0.0, 1.0),
            debug_sample_rate=_bounded_float(
                raw.get("debug_sample_rate"), 0.0, 0.0, 1.0),
            tail_buffer_events=_bounded_int(
                raw.get("tail_buffer_events"), 128, 1, 4_096),
            long_tail_sequence_threshold=_bounded_int(
                raw.get("long_tail_sequence_threshold"),
                200,
                1,
                1_000_000,
            ),
            keep_high_risk=bool(raw.get("keep_high_risk", True)),
        )

    def retention_policy(self) -> TraceRetentionPolicy:
        return TraceRetentionPolicy(
            sample_rate=self.sample_rate,
            debug_sample_rate=self.debug_sample_rate,
            tail_buffer_events=self.tail_buffer_events,
            long_tail_sequence_threshold=self.long_tail_sequence_threshold,
            keep_high_risk=self.keep_high_risk,
        )


def _bounded_int(value: object, default: int, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        return default
    if not isinstance(value, (int, float, str)):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, min(parsed, maximum))


def _bounded_float(
    value: object,
    default: float,
    minimum: float,
    maximum: float,
) -> float:
    if isinstance(value, bool):
        return default
    if not isinstance(value, (int, float, str)):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, min(parsed, maximum))


__all__ = ["ObservabilityOptions"]
