"""Immutable memory records and their stable semantic taxonomy."""

from __future__ import annotations

from ..core.layout import WorkspaceLayout
import re
import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Mapping, Optional

from ..contracts.asset import (
    AssetDeletionPlan,
    AssetEnvelope,
    AssetRetention,
    AssetScope,
    AssetSensitivity,
)
from krelcode.contracts.state_objects import (
    RebuildCostClass,
    StateAccessPolicy,
    StateConsistencyClass,
    StateObjectKind,
    StateObjectManifest,
    StateObjectStatus,
    StateScope,
    StorageCapabilities,
)
from ..contracts.catalog import MetadataVisibility, PolicyRef
from ..contracts.architecture import ResourceKind, ResourceRef
from ..contracts.ontology import CodeEntityAnchor
from ..tools.code_entity_anchor import anchors_from_metadata, parse_code_entity_anchors
from .memory_lifecycle_contract import lifecycle_penalty, lifecycle_readable

MAX_ENTRY_CHARS = 2_000
MAX_ENTRIES = 200
MAX_TAGS = 12
MAX_TAG_CHARS = 64
MAX_WHY_CHARS = 600
MAX_TOPIC_CHARS = 120
MAX_INDEX_ENTRIES = 200
MAX_INDEX_LINE_CHARS = 150
MAX_INDEX_CHARS = 24_000
INJECT_ENTRIES = 12
INJECT_CHARS = 4_000
FRAGMENT_ID = "memory:scoped"
LEGACY_FRAGMENT_ID = "memory:project"
INDEX_FRAGMENT_ID = "memory:index"

_SCOPE_PREFIX_RE = re.compile(
    r"^\s*(user|project|session)\s*:\s*(.*)$", re.IGNORECASE | re.DOTALL)
_SAFE_SESSION_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_SENSITIVE_METADATA_KEY_RE = re.compile(
    r"(?i)(?:^|[_-])(?:api[_-]?key|access[_-]?token|auth[_-]?token|"
    r"refresh[_-]?token|client[_-]?secret|secret|password|passwd|cookie|"
    r"authorization|private[_-]?key)(?:$|[_-])"
)


class MemoryScope(str, Enum):
    """Persistence boundary for one memory record."""

    USER = "user"
    PROJECT = "project"
    SESSION = "session"


class MemoryOrigin(str, Enum):
    UNSPECIFIED = "unspecified"
    USER_EXPLICIT = "user_explicit"
    AGENT_INFERRED = "agent_inferred"
    BUSINESS_FACT = "business_fact"
    SYSTEM_IMPORT = "system_import"


class MemoryStabilityLayer(str, Enum):
    UNSPECIFIED = "unspecified"
    PROFILE = "profile"
    PROJECT_POLICY = "project_policy"
    EVENT_PREFERENCE = "event_preference"


class MemoryBoundaryViolation(ValueError):
    pass


class MemoryKind(str, Enum):
    """Stable semantic class used by later retrieval/ranking stages."""

    NOTE = "note"
    PREFERENCE = "preference"
    FACT = "fact"
    WORKFLOW = "workflow"
    # Model-generated or reviewed long-term project knowledge. This is
    # contextual data only and must never be promoted to a system rule.
    KNOWLEDGE = "knowledge"


class MemoryType(str, Enum):
    """Long-term memory semantics, independent from persistence scope.

    ``MemoryKind`` remains the legacy JSONL taxonomy used by older records.
    ``MemoryType`` is the user-facing and prompt-facing classification.  The
    two are intentionally not collapsed so existing stores remain readable.
    """

    USER = "user"
    FEEDBACK = "feedback"
    PROJECT = "project"
    REFERENCE = "reference"


class MemoryClass(str, Enum):
    WORKING = "working"
    EPISODIC = "episodic"
    SEMANTIC = "semantic"
    PROCEDURAL = "procedural"


class MemoryReviewState(str, Enum):
    ACTIVE = "active"
    NEEDS_REVIEW = "needs_review"
    QUARANTINED = "quarantined"


class MemoryRevisionConflict(RuntimeError):
    """Raised when an optimistic memory write used a stale revision."""

    def __init__(self, scope: MemoryScope | str, expected: int, actual: int) -> None:
        normalized = coerce_memory_scope(scope)
        self.scope = normalized.value
        self.expected = int(expected)
        self.actual = int(actual)
        super().__init__(
            f"memory revision conflict ({self.scope}): "
            f"expected {self.expected}, actual {self.actual}"
        )


MEMORY_SCOPE_ORDER = (
    MemoryScope.USER,
    MemoryScope.PROJECT,
    MemoryScope.SESSION,
)


def coerce_memory_origin(value: MemoryOrigin | str | None) -> MemoryOrigin:
    if isinstance(value, MemoryOrigin):
        return value
    normalized = str(
        value or MemoryOrigin.UNSPECIFIED.value).strip().lower()
    aliases = {
        "explicit": MemoryOrigin.USER_EXPLICIT,
        "user": MemoryOrigin.USER_EXPLICIT,
        "inferred": MemoryOrigin.AGENT_INFERRED,
        "business": MemoryOrigin.BUSINESS_FACT,
        "import": MemoryOrigin.SYSTEM_IMPORT,
    }
    try:
        return MemoryOrigin(aliases.get(normalized, normalized))
    except ValueError as exc:
        raise ValueError(f"未知 MemoryOrigin {value!r}") from exc


def coerce_memory_stability_layer(
    value: MemoryStabilityLayer | str | None,
) -> MemoryStabilityLayer:
    if isinstance(value, MemoryStabilityLayer):
        return value
    normalized = str(
        value or MemoryStabilityLayer.UNSPECIFIED.value).strip().lower()
    aliases = {
        "user_profile": MemoryStabilityLayer.PROFILE,
        "policy": MemoryStabilityLayer.PROJECT_POLICY,
        "project": MemoryStabilityLayer.PROJECT_POLICY,
        "event": MemoryStabilityLayer.EVENT_PREFERENCE,
        "preference": MemoryStabilityLayer.EVENT_PREFERENCE,
    }
    try:
        return MemoryStabilityLayer(
            aliases.get(normalized, normalized))
    except ValueError as exc:
        raise ValueError(f"未知 MemoryStabilityLayer {value!r}") from exc


def infer_memory_origin(
    *,
    source: str,
    metadata: Mapping[str, object] | None = None,
    explicit: MemoryOrigin | str | None = None,
) -> MemoryOrigin:
    if explicit is not None:
        return coerce_memory_origin(explicit)
    configured = (metadata or {}).get("origin")
    if configured:
        return coerce_memory_origin(str(configured))
    normalized = str(source or "").strip().lower()
    if normalized.startswith("auto-memory") or normalized in {
        "auto-dream", "agent-inference",
    }:
        return MemoryOrigin.AGENT_INFERRED
    if normalized.startswith(("business", "external")):
        return MemoryOrigin.BUSINESS_FACT
    if normalized.startswith(("import", "migration")):
        return MemoryOrigin.SYSTEM_IMPORT
    if normalized in {"manual", "user", "explicit"}:
        return MemoryOrigin.USER_EXPLICIT
    return MemoryOrigin.UNSPECIFIED


def infer_memory_stability_layer(
    *,
    scope: MemoryScope | str,
    memory_type: MemoryType | str,
    memory_class: MemoryClass | str,
    metadata: Mapping[str, object] | None = None,
    explicit: MemoryStabilityLayer | str | None = None,
) -> MemoryStabilityLayer:
    if explicit is not None:
        return coerce_memory_stability_layer(explicit)
    configured = (metadata or {}).get("stability_layer")
    if configured:
        return coerce_memory_stability_layer(str(configured))
    normalized_scope = coerce_memory_scope(scope)
    normalized_type = coerce_memory_type(memory_type)
    normalized_class = coerce_memory_class(memory_class)
    if normalized_class is MemoryClass.PROCEDURAL:
        return MemoryStabilityLayer.PROJECT_POLICY
    if (
        normalized_scope is MemoryScope.USER
        and normalized_type is MemoryType.USER
    ):
        return MemoryStabilityLayer.PROFILE
    if (
        normalized_scope is MemoryScope.PROJECT
    ):
        return MemoryStabilityLayer.PROJECT_POLICY
    return MemoryStabilityLayer.EVENT_PREFERENCE


class MemoryBoundaryPolicy:
    """Keep Persona configuration outside empirical memory."""

    @staticmethod
    def validate(
        *,
        scope: MemoryScope | str,
        origin: MemoryOrigin | str,
        stability_layer: MemoryStabilityLayer | str,
        metadata: Mapping[str, object] | None = None,
    ) -> None:
        normalized_scope = coerce_memory_scope(scope)
        normalized_origin = coerce_memory_origin(origin)
        layer = coerce_memory_stability_layer(stability_layer)
        raw_metadata = dict(metadata or {})
        forbidden = {
            str(raw_metadata.get("memory_stability_layer") or "").lower(),
            str(raw_metadata.get("stability_layer") or "").lower(),
            str(raw_metadata.get("memory_origin") or "").lower(),
            str(raw_metadata.get("origin") or "").lower(),
        }
        if "persona" in forbidden:
            raise MemoryBoundaryViolation(
                "Persona 必须由 Prompt/Agent 配置治理，不能写入 Memory")
        if layer is MemoryStabilityLayer.PROFILE and (
            normalized_scope is not MemoryScope.USER
        ):
            raise MemoryBoundaryViolation(
                "Profile Memory 必须使用 user scope")
        if layer is MemoryStabilityLayer.PROJECT_POLICY and (
            normalized_scope is not MemoryScope.PROJECT
        ):
            raise MemoryBoundaryViolation(
                "Project Policy Memory 必须使用 project scope")
        if (
            normalized_origin is MemoryOrigin.BUSINESS_FACT
            and layer is MemoryStabilityLayer.PROFILE
        ):
            raise MemoryBoundaryViolation(
                "Business Fact 不能直接写入用户 Profile")
SCOPE_LABELS = {
    MemoryScope.USER: "用户",
    MemoryScope.PROJECT: "项目",
    MemoryScope.SESSION: "会话",
}

MEMORY_TYPE_ORDER = (
    MemoryType.USER,
    MemoryType.FEEDBACK,
    MemoryType.PROJECT,
    MemoryType.REFERENCE,
)
STRUCTURED_MEMORY_TYPES = frozenset((
    MemoryType.FEEDBACK,
    MemoryType.PROJECT,
))


def coerce_memory_scope(value: MemoryScope | str) -> MemoryScope:
    """Parse canonical scope names with a few user-facing aliases."""
    if isinstance(value, MemoryScope):
        return value
    normalized = str(value).strip().lower()
    aliases = {
        "global": MemoryScope.USER,
        "workspace": MemoryScope.PROJECT,
    }
    if normalized in aliases:
        return aliases[normalized]
    try:
        return MemoryScope(normalized)
    except ValueError as exc:
        allowed = ", ".join(scope.value for scope in MEMORY_SCOPE_ORDER)
        raise ValueError(f"未知记忆作用域 {value!r}；可用: {allowed}") from exc


def coerce_memory_kind(value: MemoryKind | str | None) -> MemoryKind:
    if isinstance(value, MemoryKind):
        return value
    normalized = str(value or MemoryKind.NOTE.value).strip().lower()
    try:
        return MemoryKind(normalized)
    except ValueError as exc:
        allowed = ", ".join(kind.value for kind in MemoryKind)
        raise ValueError(f"未知记忆类型 {value!r}；可用: {allowed}") from exc


def coerce_memory_type(value: MemoryType | str | None) -> MemoryType:
    """Parse the memory semantics used by MEMORY.md and prompt contracts."""
    if isinstance(value, MemoryType):
        return value
    normalized = str(value or MemoryType.REFERENCE.value).strip().lower()
    aliases = {
        "preference": MemoryType.USER,
        "correction": MemoryType.FEEDBACK,
        "knowledge": MemoryType.PROJECT,
        "note": MemoryType.REFERENCE,
        "fact": MemoryType.REFERENCE,
        "workflow": MemoryType.FEEDBACK,
    }
    if normalized in aliases:
        return aliases[normalized]
    try:
        return MemoryType(normalized)
    except ValueError as exc:
        allowed = ", ".join(item.value for item in MEMORY_TYPE_ORDER)
        raise ValueError(f"未知记忆语义类型 {value!r}；可用: {allowed}") from exc


def coerce_memory_class(value: MemoryClass | str | None) -> MemoryClass:
    if isinstance(value, MemoryClass):
        return value
    normalized = str(value or MemoryClass.SEMANTIC.value).strip().lower()
    aliases = {
        "note": MemoryClass.SEMANTIC,
        "fact": MemoryClass.SEMANTIC,
        "knowledge": MemoryClass.SEMANTIC,
        "preference": MemoryClass.SEMANTIC,
        "workflow": MemoryClass.PROCEDURAL,
    }
    try:
        return MemoryClass(aliases.get(normalized, normalized))
    except ValueError as exc:
        allowed = ", ".join(item.value for item in MemoryClass)
        raise ValueError(f"未知 MemoryClass {value!r}；可用: {allowed}") from exc


def validate_memory_structure(
    memory_type: MemoryType | str,
    why: str,
    how_to_apply: str,
) -> None:
    """Require actionable context for feedback and project memories."""
    normalized = coerce_memory_type(memory_type)
    if normalized not in STRUCTURED_MEMORY_TYPES:
        return
    missing = []
    if not str(why).strip():
        missing.append("Why")
    if not str(how_to_apply).strip():
        missing.append("How to apply")
    if missing:
        raise ValueError(
            f"{normalized.value} 类型记忆必须包含 {' / '.join(missing)}")


def default_user_memory_path(home: Optional[Path] = None) -> Path:
    base = Path(home).expanduser() if home is not None else Path.home()
    return WorkspaceLayout.for_workspace(base).memory_entries


def parse_memory_note(text: str) -> tuple[MemoryScope, str]:
    """Parse ``user: ...`` / ``project: ...`` / ``session: ...`` prefixes.

    A note without a known prefix defaults to project scope, preserving the
    original single-scope ``#`` shortcut behaviour.
    """
    raw = str(text).strip()
    match = _SCOPE_PREFIX_RE.match(raw)
    if match is None:
        return MemoryScope.PROJECT, raw
    return coerce_memory_scope(match.group(1)), match.group(2).strip()


@dataclass(frozen=True)
class MemoryEntry:
    """One immutable memory record independent of its storage backend."""

    id: str
    text: str
    created_at: str
    scope: MemoryScope | str = MemoryScope.PROJECT
    kind: MemoryKind | str = MemoryKind.NOTE
    source: str = "manual"
    tags: tuple[str, ...] = ()
    updated_at: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)
    pinned: bool = False
    memory_type: MemoryType | str = MemoryType.REFERENCE
    origin: MemoryOrigin | str = MemoryOrigin.UNSPECIFIED
    stability_layer: MemoryStabilityLayer | str = (
        MemoryStabilityLayer.UNSPECIFIED)
    topic: str = ""
    why: str = ""
    how_to_apply: str = ""
    revision: int = 1
    writer_id: str = ""
    memory_class: MemoryClass | str = MemoryClass.SEMANTIC
    last_verified_at: str = ""
    last_used_at: str = ""
    use_count: int = 0
    success_count: int = 0
    failure_count: int = 0
    last_outcome: str = ""
    confidence: float = 0.5
    applicability: str = ""
    source_event_id: str = ""
    conflict_ids: tuple[str, ...] = ()
    supersedes: tuple[str, ...] = ()
    review_state: MemoryReviewState | str = MemoryReviewState.ACTIVE
    lifecycle_status: StateObjectStatus | str = StateObjectStatus.ACTIVE
    asset: Optional[AssetEnvelope] = None
    code_entities: tuple[CodeEntityAnchor, ...] = ()

    def __post_init__(self) -> None:
        if not str(self.id).strip():
            raise ValueError("memory entry id 不能为空")
        if not str(self.text).strip():
            raise ValueError("memory entry text 不能为空")
        scope = coerce_memory_scope(self.scope)
        kind = coerce_memory_kind(self.kind)
        memory_type = coerce_memory_type(self.memory_type)
        tags: list[str] = []
        for raw in self.tags:
            tag = " ".join(str(raw).split())
            if tag and tag not in tags:
                tags.append(tag[:MAX_TAG_CHARS])
        metadata = dict(self.metadata) if isinstance(self.metadata, Mapping) else {}
        anchors: dict[str, CodeEntityAnchor] = {
            item.entity_id: item
            for item in (
                *parse_code_entity_anchors(self.code_entities),
                *anchors_from_metadata(metadata),
            )
        }
        metadata["code_entities"] = [
            item.to_dict() for item in anchors.values()
        ]
        why = " ".join(str(self.why or "").split())[:MAX_WHY_CHARS]
        how_to_apply = " ".join(
            str(self.how_to_apply or "").split())[:MAX_WHY_CHARS]
        if memory_type in STRUCTURED_MEMORY_TYPES and (
            not why or not how_to_apply
        ):
            metadata.setdefault("original_memory_type", memory_type.value)
            metadata["memory_type_downgraded"] = True
            memory_type = MemoryType.REFERENCE
        object.__setattr__(self, "id", str(self.id))
        object.__setattr__(self, "text", str(self.text))
        object.__setattr__(self, "created_at", str(self.created_at))
        object.__setattr__(self, "updated_at", str(self.updated_at or self.created_at))
        object.__setattr__(self, "scope", scope)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "source", str(self.source or "manual"))
        object.__setattr__(self, "tags", tuple(tags[:MAX_TAGS]))
        object.__setattr__(self, "metadata", metadata)
        object.__setattr__(self, "pinned", bool(self.pinned))
        object.__setattr__(self, "memory_type", memory_type)
        object.__setattr__(
            self,
            "origin",
            infer_memory_origin(
                source=self.source,
                metadata=metadata,
                explicit=(
                    self.origin
                    if coerce_memory_origin(self.origin)
                    is not MemoryOrigin.UNSPECIFIED
                    else None
                ),
            ),
        )
        object.__setattr__(
            self,
            "stability_layer",
            infer_memory_stability_layer(
                scope=scope,
                memory_type=memory_type,
                memory_class=self.memory_class,
                metadata=metadata,
                explicit=(
                    self.stability_layer
                    if coerce_memory_stability_layer(self.stability_layer)
                    is not MemoryStabilityLayer.UNSPECIFIED
                    else None
                ),
            ),
        )
        MemoryBoundaryPolicy.validate(
            scope=scope,
            origin=self.origin,
            stability_layer=self.stability_layer,
            metadata=metadata,
        )
        object.__setattr__(
            self, "topic", " ".join(str(self.topic or "").split())[:MAX_TOPIC_CHARS])
        object.__setattr__(self, "why", why)
        object.__setattr__(self, "how_to_apply", how_to_apply)
        object.__setattr__(self, "revision", max(1, int(self.revision)))
        object.__setattr__(self, "writer_id", str(self.writer_id or ""))
        try:
            memory_class_value = coerce_memory_class(self.memory_class)
        except ValueError:
            memory_class_value = MemoryClass.SEMANTIC
        object.__setattr__(self, "memory_class", memory_class_value)
        object.__setattr__(
            self, "last_verified_at", str(self.last_verified_at or ""))
        object.__setattr__(
            self, "last_used_at", str(self.last_used_at or ""))
        for name in ("use_count", "success_count", "failure_count"):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name) or 0)))
        object.__setattr__(
            self, "last_outcome", str(self.last_outcome or ""))
        raw_confidence = metadata.get("confidence", self.confidence)
        try:
            confidence_value = float(str(raw_confidence))
        except (TypeError, ValueError):
            confidence_value = 0.5
        object.__setattr__(
            self,
            "confidence",
            round(max(0.0, min(confidence_value, 1.0)), 4),
        )
        object.__setattr__(
            self,
            "applicability",
            " ".join(str(self.applicability or "").split())[:MAX_WHY_CHARS],
        )
        object.__setattr__(
            self, "source_event_id", str(self.source_event_id or "").strip())
        object.__setattr__(
            self,
            "conflict_ids",
            tuple(dict.fromkeys(
                text for item in self.conflict_ids
                if (text := str(item).strip())
            )),
        )
        object.__setattr__(
            self,
            "supersedes",
            tuple(dict.fromkeys(
                text for item in self.supersedes
                if (text := str(item).strip())
            )),
        )
        object.__setattr__(
            self, "review_state", MemoryReviewState(self.review_state))
        object.__setattr__(self, "lifecycle_status", StateObjectStatus(self.lifecycle_status))
        object.__setattr__(
            self,
            "code_entities",
            tuple(sorted(
                anchors.values(),
                key=lambda item: item.entity_id,
            )),
        )
        if self.asset is None:
            object.__setattr__(self, "asset", AssetEnvelope(
                asset_id=self.id,
                asset_type="memory",
                scope={
                    MemoryScope.USER: AssetScope.USER,
                    MemoryScope.PROJECT: AssetScope.PROJECT,
                    MemoryScope.SESSION: AssetScope.SESSION,
                }[scope],
                owner=str(metadata.get("owner") or ""),
                tenant_id=str(metadata.get("tenant_id") or ""),
                organization_id=str(
                    metadata.get("organization_id") or ""),
                project_id=str(metadata.get("project_id") or ""),
                user_id=(
                    str(metadata.get("user_id") or "")
                    if scope is MemoryScope.USER else ""),
                session_id=(
                    str(metadata.get("session_id") or "")
                    if scope is MemoryScope.SESSION else ""),
                version=str(self.revision),
                created_at=_iso_timestamp(self.created_at),
                updated_at=_iso_timestamp(self.updated_at),
                last_verified_at=_iso_timestamp(self.last_verified_at),
                content_digest=hashlib.sha256(
                    self.text.encode("utf-8")).hexdigest(),
                policy_version=str(
                    metadata.get("policy_version") or ""),
                sensitivity=str(
                    metadata.get("sensitivity")
                    or AssetSensitivity.INTERNAL.value),
                retention=str(
                    metadata.get("retention")
                    or (
                        AssetRetention.SESSION.value
                        if scope is MemoryScope.SESSION
                        else AssetRetention.PROJECT.value
                    )),
                expires_at=_optional_float(metadata.get("expires_at")),
                derived_from=_string_tuple(metadata.get("derived_from")),
                metadata={"memory_scope": scope.value},
            ))

    @property
    def scope_value(self) -> str:
        return coerce_memory_scope(self.scope).value

    @property
    def kind_value(self) -> str:
        return coerce_memory_kind(self.kind).value

    @property
    def memory_type_value(self) -> str:
        return coerce_memory_type(self.memory_type).value

    @property
    def sensitivity_value(self) -> str:
        return AssetSensitivity(
            self.asset.sensitivity
            if self.asset is not None
            else self.metadata.get("sensitivity", "internal")
        ).value

    @property
    def is_structured(self) -> bool:
        memory_type = coerce_memory_type(self.memory_type)
        return (
            memory_type not in STRUCTURED_MEMORY_TYPES
            or bool(self.why and self.how_to_apply)
        )

    def as_record(self) -> dict[str, object]:
        """JSON-compatible representation used by the scoped JSONL files."""
        return {
            "id": self.id,
            "text": self.text,
            "scope": self.scope_value,
            "kind": self.kind_value,
            "source": self.source,
            "tags": list(self.tags),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "metadata": dict(self.metadata),
            "code_entities": [
                item.to_dict() for item in self.code_entities
            ],
            "pinned": self.pinned,
            "memory_type": self.memory_type_value,
            "origin": MemoryOrigin(self.origin).value,
            "stability_layer": MemoryStabilityLayer(
                self.stability_layer).value,
            "topic": self.topic,
            "why": self.why,
            "how_to_apply": self.how_to_apply,
            "revision": self.revision,
            "writer_id": self.writer_id,
            "memory_class": MemoryClass(self.memory_class).value,
            "last_verified_at": self.last_verified_at,
            "last_used_at": self.last_used_at,
            "use_count": self.use_count,
            "success_count": self.success_count,
            "failure_count": self.failure_count,
            "last_outcome": self.last_outcome,
            "confidence": self.confidence,
            "applicability": self.applicability,
            "source_event_id": self.source_event_id,
            "conflict_ids": list(self.conflict_ids),
            "supersedes": list(self.supersedes),
            "review_state": MemoryReviewState(self.review_state).value,
            "lifecycle_status": StateObjectStatus(self.lifecycle_status).value,
            "asset": self.asset.to_dict() if self.asset is not None else {},
        }

@dataclass(frozen=True)
class MemoryTopic:
    """One generated Markdown topic view over authoritative JSONL entries."""

    filename: str
    title: str
    hook: str
    memory_type: MemoryType
    scope: MemoryScope
    entries: tuple[MemoryEntry, ...]
    pinned: bool = False
    updated_at: str = ""

    @property
    def relative_path(self) -> str:
        return f"topics/{self.filename}"

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(entry.id for entry in self.entries)

@dataclass(frozen=True)
class MemoryIndexSnapshot:
    """Bounded MEMORY.md content plus the exact entries represented by it."""

    text: str
    topics: tuple[MemoryTopic, ...]
    entries: tuple[MemoryEntry, ...]
    truncated: int = 0

@dataclass(frozen=True)
class MemoryStoreSnapshot:
    """One disk read worth of dashboard and prompt-accounting data."""

    entries: tuple[MemoryEntry, ...] = ()
    total_entries: int = 0
    tokens: int = 0


@dataclass(frozen=True)
class MemoryMigrationReport:
    """Machine-checkable result of normalizing one memory scope file."""

    scope: str
    path: str
    scanned: int = 0
    migrated: int = 0
    kept: int = 0
    duplicates: int = 0
    skipped: int = 0
    changed: bool = False
    backup_path: str = ""


@dataclass(frozen=True)
class MemoryDeletionReport:
    entry_id: str
    removed: Optional[MemoryEntry] = None
    plan: Optional[AssetDeletionPlan] = None
    index_refreshed: bool = False
    removed_ids: tuple[str, ...] = ()
    quarantined_ids: tuple[str, ...] = ()
    tombstone_ids: tuple[str, ...] = ()


def _optional_float(value: object) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _string_tuple(value: object) -> tuple[str, ...]:
    values: tuple[object, ...]
    if isinstance(value, str):
        values = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = tuple(value)
    else:
        values = ()
    return tuple(
        text for item in values
        if (text := str(item).strip())
    )


def _iso_timestamp(value: str) -> float:
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return 0.0


def memory_lifecycle_score(
    entry: MemoryEntry,
    *,
    now: float | None = None,
) -> float:
    """Rank verified and repeatedly successful memory above stale notes."""
    confidence = max(
        entry.confidence,
        _optional_float(entry.metadata.get("confidence")) or 0.0,
    )
    attempts = entry.success_count + entry.failure_count
    success_rate = (
        entry.success_count / attempts if attempts else 0.5)
    verification = 0.0
    if entry.last_verified_at:
        try:
            verified = datetime.fromisoformat(entry.last_verified_at)
            current = (
                datetime.now(timezone.utc)
                if now is None
                else datetime.fromtimestamp(now, timezone.utc)
            )
            age_days = max(
                0.0, (current - verified.astimezone(timezone.utc)).days)
            verification = max(0.0, 1.0 - min(age_days / 90.0, 1.0))
        except (TypeError, ValueError):
            verification = 0.0
    recency = 0.0
    activity = entry.last_used_at or entry.updated_at or entry.created_at
    if activity:
        try:
            active_at = datetime.fromisoformat(activity)
            current = (
                datetime.now(timezone.utc)
                if now is None
                else datetime.fromtimestamp(now, timezone.utc)
            )
            age_days = max(
                0.0, (current - active_at.astimezone(timezone.utc)).days)
            recency = max(0.0, 1.0 - min(age_days / 180.0, 1.0))
        except (TypeError, ValueError):
            recency = 0.0
    review_penalty = lifecycle_penalty(entry.review_state, entry.lifecycle_status)
    return (
        confidence
        + success_rate
        + verification
        + recency * 0.5
        - min(entry.failure_count, 5) * 0.1
        - review_penalty
    )


def memory_asset_active(entry: MemoryEntry, *, now: float | None = None) -> bool:
    if not lifecycle_readable(entry.lifecycle_status):
        return False
    asset = entry.asset
    status = (
        getattr(asset.status, "value", asset.status) if asset is not None else ""
    )
    if asset is None or status != "active":
        return False
    current = now if now is not None else datetime.now(
        timezone.utc).timestamp()
    return asset.expires_at is None or asset.expires_at > current


def memory_asset_allowed(
    entry: MemoryEntry,
    *,
    principal_id: str = "",
    tenant_id: str = "",
    organization_id: str = "",
    project_id: str = "",
    session_id: str = "",
    task_id: str = "",
) -> bool:
    if entry.review_state is MemoryReviewState.QUARANTINED:
        return False
    if coerce_memory_class(entry.memory_class) is MemoryClass.WORKING:
        return False
    if not memory_asset_active(entry):
        return False
    asset = entry.asset
    if asset is None:
        return True
    allowed, _reason = asset.allows_identity(
        principal_id=principal_id,
        tenant_id=tenant_id,
        organization_id=organization_id,
        project_id=project_id,
        session_id=session_id,
        task_id=task_id,
        require_scope_context=any((
            principal_id, tenant_id, organization_id, project_id,
            session_id, task_id,
        )),
    )
    return allowed


def memory_entry_state_object(entry: MemoryEntry) -> StateObjectManifest:
    asset = entry.asset
    metadata = entry.metadata
    visibility = {
        MemoryScope.USER: MetadataVisibility.PRIVATE,
        MemoryScope.PROJECT: MetadataVisibility.PROJECT,
        MemoryScope.SESSION: MetadataVisibility.PRIVATE,
    }[MemoryScope(entry.scope)]
    return StateObjectManifest(
        object_id=entry.id,
        object_kind=StateObjectKind.MEMORY,
        scope=_memory_state_scope(entry.scope),
        tenant_id=str(asset.tenant_id if asset is not None else ""),
        principal_id=str(asset.user_id if asset is not None else ""),
        project_id=str(asset.project_id if asset is not None else ""),
        workspace_id=str(metadata.get("workspace_id") or ""),
        agent_id=str(metadata.get("agent_id") or ""),
        execution_id=str(metadata.get("execution_id") or ""),
        session_id=str(asset.session_id if asset is not None else ""),
        owner=str(asset.owner if asset is not None else ""),
        source=entry.source,
        source_system="memory-runtime",
        version=str(entry.revision),
        digest=str(asset.content_digest if asset is not None else ""),
        size_bytes=len(entry.text.encode("utf-8")),
        rebuildable=False,
        rebuild_cost_class=RebuildCostClass.NONE,
        retention_rule_id=(
            "memory:"
            f"{coerce_memory_stability_layer(entry.stability_layer).value}"
        ),
        status=StateObjectStatus(entry.lifecycle_status),
        sensitivity=str(
            asset.sensitivity if asset is not None else "internal"),
        retention=str(asset.retention if asset is not None else ""),
        last_used_at=_iso_timestamp(entry.last_used_at),
        access_count=entry.use_count,
        last_verified_at=_iso_timestamp(entry.last_verified_at),
        stale_source=(
            ("memory-revalidation",)
            if entry.review_state is MemoryReviewState.NEEDS_REVIEW else ()
        ),
        consistency_class=StateConsistencyClass.OBJECT_VERSIONED,
        physical_backend="memory_store",
        access_policy=StateAccessPolicy(
            allowed_principal_ids=(
                (str(asset.user_id),)
                if asset is not None and asset.user_id
                else ()
            ),
            sensitivity=str(
                asset.sensitivity if asset is not None else "internal"),
        ),
        policy_ref=PolicyRef(
            policy_id="memory-default",
            version=(
                str(asset.policy_version or "1")
                if asset is not None else "1"
            ),
            sensitivity=str(
                asset.sensitivity if asset is not None else "internal"),
            visibility=visibility,
            retention=str(
                asset.retention if asset is not None else ""),
        ),
        resource_ref=ResourceRef(
            ref_id="",
            kind=ResourceKind.MEMORY,
            stable_id=entry.id,
            version=str(entry.revision),
            digest=str(asset.content_digest if asset is not None else ""),
            uri=f"memory:{entry.id}",
            tenant_id=str(asset.tenant_id if asset is not None else ""),
            owner_principal_id=str(
                asset.user_id if asset is not None else ""),
            storage_backend="memory_store",
        ),
        derived_from=(
            asset.derived_from if asset is not None else ()),
        metadata={
            "memory_type": (
                entry.memory_type.value
                if hasattr(entry.memory_type, "value")
                else str(entry.memory_type)
            ),
            "memory_class": (
                entry.memory_class.value
                if hasattr(entry.memory_class, "value")
                else str(entry.memory_class)
            ),
            "memory_origin": MemoryOrigin(entry.origin).value,
            "memory_stability_layer": MemoryStabilityLayer(
                entry.stability_layer).value,
            "confidence": entry.confidence,
            "code_entities": [
                item.to_dict() for item in entry.code_entities
            ],
        },
    )


def memory_storage_capabilities() -> StorageCapabilities:
    return StorageCapabilities(
        backend="memory_store",
        append_only=True,
        object_versioning=True,
        full_text_search=True,
        vector_search=False,
        graph_relations=False,
        snapshot=True,
        atomic_delete=True,
        consistency_model="optimistic_revision",
    )


def _memory_state_scope(scope: MemoryScope | str) -> StateScope:
    return {
        MemoryScope.SESSION: StateScope.SESSION,
        MemoryScope.USER: StateScope.USER,
        MemoryScope.PROJECT: StateScope.PROJECT,
    }.get(MemoryScope(scope), StateScope.TENANT)
