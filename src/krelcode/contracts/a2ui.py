"""A2UI v0.9 declarative Surface, Component and Action contracts."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Sequence

A2UI_VERSION = "v0.9"
A2UI_BASIC_CATALOG_ID = "krelcode.basic.v1"


@dataclass(frozen=True)
class A2UIComponent:
    id: str
    component: str
    props: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("id", "component"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.id or not self.component:
            raise ValueError("A2UIComponent 缺少 id/component")
        object.__setattr__(
            self, "props", MappingProxyType(dict(self.props)))

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "component": self.component,
            **dict(self.props),
        }


@dataclass(frozen=True)
class A2UISurface:
    surface_id: str
    root: str
    components: tuple[A2UIComponent, ...]
    catalog_id: str = A2UI_BASIC_CATALOG_ID
    data_model: Mapping[str, object] = field(default_factory=dict)
    theme: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("surface_id", "root", "catalog_id"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.surface_id or not self.root or not self.catalog_id:
            raise ValueError("A2UISurface 缺少 surface/root/catalog id")
        object.__setattr__(self, "components", tuple(self.components))
        if not self.components:
            raise ValueError("A2UISurface.components 不能为空")
        object.__setattr__(
            self, "data_model", MappingProxyType(dict(self.data_model)))
        object.__setattr__(
            self, "theme", MappingProxyType(dict(self.theme)))

    def to_messages(self) -> tuple[Mapping[str, object], ...]:
        return (
            {
                "version": A2UI_VERSION,
                "createSurface": {
                    "surfaceId": self.surface_id,
                    "catalogId": self.catalog_id,
                    **({"theme": dict(self.theme)} if self.theme else {}),
                },
            },
            {
                "version": A2UI_VERSION,
                "updateComponents": {
                    "surfaceId": self.surface_id,
                    "components": [
                        component.to_dict()
                        for component in self.components
                    ],
                },
            },
            {
                "version": A2UI_VERSION,
                "updateDataModel": {
                    "surfaceId": self.surface_id,
                    "path": "/",
                    "value": dict(self.data_model),
                },
            },
        )


@dataclass(frozen=True)
class A2UIAction:
    name: str
    surface_id: str
    source_component_id: str
    context: Mapping[str, object] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)
    thread_id: str = ""
    user_id: str = ""
    tenant_id: str = ""

    def __post_init__(self) -> None:
        for name in (
            "name",
            "surface_id",
            "source_component_id",
            "thread_id",
            "user_id",
            "tenant_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.name:
            raise ValueError("A2UIAction.name 不能为空")
        if not self.surface_id:
            raise ValueError("A2UIAction.surfaceId 不能为空")
        object.__setattr__(
            self, "context", MappingProxyType(dict(self.context)))
        object.__setattr__(
            self, "timestamp", max(0.0, float(self.timestamp)))

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "A2UIAction":
        action_raw = raw.get("action")
        action = (
            dict(action_raw)
            if isinstance(action_raw, Mapping) else dict(raw)
        )
        context_raw = action.get("context")
        context = dict(context_raw) if isinstance(context_raw, Mapping) else {}
        metadata = raw.get("forwardedProps")
        metadata_map = (
            dict(metadata) if isinstance(metadata, Mapping) else {})
        return cls(
            name=str(action.get("name") or ""),
            surface_id=str(
                action.get("surfaceId")
                or action.get("surface_id")
                or ""),
            source_component_id=str(
                action.get("sourceComponentId")
                or action.get("source_component_id")
                or ""),
            context=context,
            timestamp=_float(action.get("timestamp"), time.time()),
            thread_id=str(
                raw.get("threadId")
                or raw.get("thread_id")
                or metadata_map.get("threadId")
                or ""),
            user_id=str(
                raw.get("userId")
                or metadata_map.get("userId")
                or ""),
            tenant_id=str(
                raw.get("tenantId")
                or metadata_map.get("tenantId")
                or ""),
        )


def a2ui_component(
    component_id: str,
    component: str,
    **props: object,
) -> A2UIComponent:
    return A2UIComponent(component_id, component, props)


def a2ui_children(value: Sequence[str]) -> tuple[str, ...]:
    return tuple(str(item) for item in value)


def _float(value: object, default: float) -> float:
    try:
        return float(str(value)) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


__all__ = [
    "A2UI_BASIC_CATALOG_ID",
    "A2UI_VERSION",
    "A2UIAction",
    "A2UIComponent",
    "A2UISurface",
    "a2ui_children",
    "a2ui_component",
]
