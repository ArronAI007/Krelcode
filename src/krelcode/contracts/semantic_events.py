"""Provider-neutral categories for externally observable task events."""

from __future__ import annotations

from enum import Enum


class SemanticCategory(str, Enum):
    TEXT = "text"
    PROGRESS = "progress"
    TOOL = "tool"
    STATE = "state"
    APPROVAL = "approval"
    ARTIFACT = "artifact"
    ERROR = "error"
    USAGE = "usage"
    INTERNAL = "internal"


class EventVisibility(str, Enum):
    USER = "user"
    OPERATOR = "operator"
    DEBUG = "debug"
    INTERNAL = "internal"


__all__ = ["EventVisibility", "SemanticCategory"]
