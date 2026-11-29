"""Durable Task Directive and interrupt contracts."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Sequence

from ..core.messages import ImageRef


class DirectiveKind(str, Enum):
    ADD_REQUIREMENT = "add_requirement"
    NARROW_SCOPE = "narrow_scope"
    CHANGE_PRIORITY = "change_priority"
    STOP_ACTION = "stop_action"
    PAUSE_TASK = "pause_task"
    REPLACE_PLAN = "replace_plan"
    CANCEL_TASK = "cancel_task"


class DirectivePriority(str, Enum):
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"


class DirectiveStatus(str, Enum):
    PENDING = "pending"
    APPLIED = "applied"
    SUPERSEDED = "superseded"
    REJECTED = "rejected"


class InterruptScope(str, Enum):
    ACTION = "action"
    TASK = "task"


@dataclass(frozen=True)
class TaskDirective:
    """High-priority user instruction that participates in task state."""

    directive_id: str
    text: str
    kind: DirectiveKind | str = DirectiveKind.ADD_REQUIREMENT
    priority: DirectivePriority | str = DirectivePriority.HIGH
    status: DirectiveStatus | str = DirectiveStatus.PENDING
    sequence: int = 0
    task_id: str = ""
    session_id: str = ""
    source: str = "user"
    images: tuple[ImageRef, ...] = ()
    target_plan_node_ids: tuple[str, ...] = ()
    supersedes: tuple[str, ...] = ()
    requires_replan: bool = False
    requires_reapproval: bool = False
    affects_acceptance: bool = False
    expires_at: Optional[float] = None
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("directive_id", "text", "task_id", "session_id", "source"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.directive_id:
            object.__setattr__(
                self, "directive_id", f"directive-{uuid.uuid4().hex[:16]}")
        if not self.text:
            raise ValueError("TaskDirective.text 不能为空")
        object.__setattr__(self, "kind", DirectiveKind(self.kind))
        object.__setattr__(self, "priority", DirectivePriority(self.priority))
        object.__setattr__(self, "status", DirectiveStatus(self.status))
        object.__setattr__(self, "sequence", max(0, int(self.sequence)))
        object.__setattr__(self, "images", tuple(self.images or ()))
        for name in ("target_plan_node_ids", "supersedes"):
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
            self, "requires_replan", bool(self.requires_replan))
        object.__setattr__(
            self, "requires_reapproval", bool(self.requires_reapproval))
        object.__setattr__(
            self, "affects_acceptance", bool(self.affects_acceptance))
        if self.expires_at is not None:
            object.__setattr__(self, "expires_at", float(self.expires_at))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def digest(self) -> str:
        return _digest(self.to_dict(include_digest=False))

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        record: dict[str, object] = {
            "directive_id": self.directive_id,
            "text": self.text,
            "kind": DirectiveKind(self.kind).value,
            "priority": DirectivePriority(self.priority).value,
            "status": DirectiveStatus(self.status).value,
            "sequence": self.sequence,
            "task_id": self.task_id,
            "session_id": self.session_id,
            "source": self.source,
            "images": [
                {
                    "media_type": image.media_type,
                    "data_b64": image.data_b64,
                    "source_path": image.source_path,
                }
                for image in self.images
            ],
            "target_plan_node_ids": list(self.target_plan_node_ids),
            "supersedes": list(self.supersedes),
            "requires_replan": self.requires_replan,
            "requires_reapproval": self.requires_reapproval,
            "affects_acceptance": self.affects_acceptance,
            "expires_at": self.expires_at,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }
        if include_digest:
            record["directive_digest"] = self.digest
        return record

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "TaskDirective":
        raw_images = raw.get("images")
        images: list[ImageRef] = []
        if isinstance(raw_images, list):
            for item in raw_images:
                if not isinstance(item, Mapping):
                    continue
                images.append(ImageRef(
                    media_type=str(item.get("media_type") or ""),
                    data_b64=str(item.get("data_b64") or ""),
                    source_path=(
                        str(item["source_path"])
                        if item.get("source_path") is not None else None),
                ))
        return cls(
            directive_id=str(raw.get("directive_id") or ""),
            text=str(raw.get("text") or ""),
            kind=str(raw.get("kind") or DirectiveKind.ADD_REQUIREMENT.value),
            priority=str(
                raw.get("priority") or DirectivePriority.HIGH.value),
            status=str(raw.get("status") or DirectiveStatus.PENDING.value),
            sequence=_int(raw.get("sequence")),
            task_id=str(raw.get("task_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            source=str(raw.get("source") or "user"),
            images=tuple(images),
            target_plan_node_ids=_strings(raw.get("target_plan_node_ids")),
            supersedes=_strings(raw.get("supersedes")),
            requires_replan=bool(raw.get("requires_replan", False)),
            requires_reapproval=bool(raw.get("requires_reapproval", False)),
            affects_acceptance=bool(raw.get("affects_acceptance", False)),
            expires_at=_optional_float(raw.get("expires_at")),
            created_at=_float(raw.get("created_at")),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class DirectiveApplication:
    directive_id: str
    status: DirectiveStatus | str
    applied_at: float = field(default_factory=time.time)
    plan_revision_id: str = ""
    requires_reapproval: bool = False
    evidence: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "directive_id", str(self.directive_id or "").strip())
        if not self.directive_id:
            raise ValueError("DirectiveApplication.directive_id 不能为空")
        object.__setattr__(self, "status", DirectiveStatus(self.status))
        object.__setattr__(
            self, "applied_at", max(0.0, float(self.applied_at)))
        object.__setattr__(
            self, "plan_revision_id", str(self.plan_revision_id or "").strip())
        object.__setattr__(
            self, "requires_reapproval", bool(self.requires_reapproval))
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))

    def to_dict(self) -> dict[str, object]:
        return {
            "directive_id": self.directive_id,
            "status": DirectiveStatus(self.status).value,
            "applied_at": self.applied_at,
            "plan_revision_id": self.plan_revision_id,
            "requires_reapproval": self.requires_reapproval,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class InterruptRequest:
    """One explicit interrupt request, separate from task cancellation."""

    request_id: str
    task_id: str
    reason: str = ""
    scope: InterruptScope | str = InterruptScope.ACTION
    action_id: str = ""
    operator: str = ""
    force: bool = False
    requested_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "request_id", "task_id", "reason", "action_id", "operator",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.request_id or not self.task_id:
            raise ValueError("InterruptRequest 缺少 request/task id")
        object.__setattr__(self, "scope", InterruptScope(self.scope))
        object.__setattr__(self, "force", bool(self.force))
        object.__setattr__(
            self, "requested_at", max(0.0, float(self.requested_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "request_id": self.request_id,
            "task_id": self.task_id,
            "reason": self.reason,
            "scope": InterruptScope(self.scope).value,
            "action_id": self.action_id,
            "operator": self.operator,
            "force": self.force,
            "requested_at": self.requested_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "InterruptRequest":
        return cls(
            request_id=str(raw.get("request_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            reason=str(raw.get("reason") or ""),
            scope=str(raw.get("scope") or InterruptScope.ACTION.value),
            action_id=str(raw.get("action_id") or ""),
            operator=str(raw.get("operator") or ""),
            force=bool(raw.get("force", False)),
            requested_at=_float(raw.get("requested_at")),
            metadata=_mapping(raw.get("metadata")),
        )


def directive_from_text(
    text: str,
    *,
    task_id: str = "",
    session_id: str = "",
    images: tuple[ImageRef, ...] = (),
    kind: DirectiveKind | str = DirectiveKind.ADD_REQUIREMENT,
    priority: DirectivePriority | str = DirectivePriority.HIGH,
    sequence: int = 0,
) -> TaskDirective:
    normalized = " ".join(str(text or "").split())
    if not normalized:
        raise ValueError("Steering text 不能为空")
    resolved_kind = DirectiveKind(kind)
    requires_replan = resolved_kind in {
        DirectiveKind.NARROW_SCOPE,
        DirectiveKind.CHANGE_PRIORITY,
        DirectiveKind.STOP_ACTION,
        DirectiveKind.REPLACE_PLAN,
    }
    return TaskDirective(
        directive_id="",
        text=normalized,
        kind=resolved_kind,
        priority=priority,
        task_id=task_id,
        session_id=session_id,
        images=images,
        sequence=sequence,
        requires_replan=requires_replan,
        requires_reapproval=resolved_kind in {
            DirectiveKind.REPLACE_PLAN,
            DirectiveKind.STOP_ACTION,
        },
        affects_acceptance=resolved_kind in {
            DirectiveKind.NARROW_SCOPE,
            DirectiveKind.REPLACE_PLAN,
            DirectiveKind.PAUSE_TASK,
            DirectiveKind.CANCEL_TASK,
        },
    )


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


def _mapping(value: object) -> Mapping[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _strings(value: object) -> tuple[str, ...]:
    values: Sequence[object]
    if isinstance(value, str):
        values = (value,)
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        values = ()
    return tuple(dict.fromkeys(
        str(item).strip() for item in values if str(item).strip()))


def _int(value: object) -> int:
    try:
        return int(str(value)) if value not in (None, "") else 0
    except (TypeError, ValueError):
        return 0


def _float(value: object) -> float:
    try:
        return float(str(value)) if value not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


def _optional_float(value: object) -> Optional[float]:
    return None if value in (None, "") else _float(value)


__all__ = [
    "DirectiveApplication",
    "DirectiveKind",
    "DirectivePriority",
    "DirectiveStatus",
    "InterruptRequest",
    "InterruptScope",
    "TaskDirective",
    "directive_from_text",
]
