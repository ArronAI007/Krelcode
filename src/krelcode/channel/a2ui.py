"""Trusted A2UI catalog and semantic-event to declarative Surface mapping."""

from __future__ import annotations

import re
from typing import Callable, Mapping, Optional

from ..contracts.a2ui import (
    A2UI_BASIC_CATALOG_ID,
    A2UIAction,
    A2UIComponent,
    A2UISurface,
)
from ..contracts.channel import ChannelBinding
from ..core.events import (
    ApprovalRequested,
    ArtifactLifecycleChanged,
    PlanUpdated,
    ProgressUpdated,
    RunCancelled,
    RunFailed,
    RunFinished,
    SideEffectConfirmationRequired,
    TaskStateChanged,
    UserInputRequested,
)
from ..core.redact import SecretRedactor
from ..core.session_events import SessionEvent

_A2UI_FORBIDDEN_PROPS = {
    "html",
    "innerHTML",
    "script",
    "scriptUrl",
    "onClick",
    "onLoad",
    "style",
}


class A2UICatalogError(ValueError):
    pass


class TrustedA2UICatalog:
    """Fail-closed allowlist for components rendered by local client code."""

    COMPONENTS: Mapping[str, frozenset[str]] = {
        "Text": frozenset({
            "text", "variant", "maxLines", "tone",
        }),
        "Card": frozenset({
            "title", "description", "child", "children", "tone",
        }),
        "Column": frozenset({"children", "gap", "align"}),
        "Row": frozenset({"children", "gap", "align", "wrap"}),
        "List": frozenset({"children", "ordered"}),
        "Button": frozenset({
            "text", "action", "variant", "disabled",
        }),
        "TextField": frozenset({
            "name", "label", "placeholder", "value", "required",
            "secret", "multiline",
        }),
        "ChoicePicker": frozenset({
            "name", "label", "options", "value", "required",
        }),
        "Divider": frozenset(),
        "Badge": frozenset({"text", "tone"}),
    }

    def validate_surface(self, surface: A2UISurface) -> None:
        if surface.catalog_id != A2UI_BASIC_CATALOG_ID:
            raise A2UICatalogError(
                f"未知 A2UI catalog: {surface.catalog_id}")
        ids: set[str] = set()
        for component in surface.components:
            if component.id in ids:
                raise A2UICatalogError(
                    f"重复 A2UI component id: {component.id}")
            ids.add(component.id)
            self.validate_component(component)
        if surface.root not in ids:
            raise A2UICatalogError("A2UI root component 不存在")
        for component in surface.components:
            for child in _children(component.props):
                if child not in ids:
                    raise A2UICatalogError(
                        f"A2UI component {component.id} 引用未知 child: {child}")

    def validate_component(self, component: A2UIComponent) -> None:
        allowed = self.COMPONENTS.get(component.component)
        if allowed is None:
            raise A2UICatalogError(
                f"未受信的 A2UI component: {component.component}")
        keys = set(component.props)
        forbidden = keys & _A2UI_FORBIDDEN_PROPS
        if forbidden:
            raise A2UICatalogError(
                f"A2UI component {component.id} 包含禁止属性: "
                f"{', '.join(sorted(forbidden))}")
        unknown = keys - allowed
        if unknown:
            raise A2UICatalogError(
                f"A2UI component {component.id}/{component.component} "
                f"包含未知属性: {', '.join(sorted(unknown))}")
        if component.component == "Button":
            action = component.props.get("action")
            if not isinstance(action, Mapping):
                raise A2UICatalogError("A2UI Button.action 必须是 object")
            if not str(action.get("name") or "").strip():
                raise A2UICatalogError("A2UI Button.action 缺少 name")
            context = action.get("context")
            if context is not None and not isinstance(context, Mapping):
                raise A2UICatalogError(
                    "A2UI Button.action.context 必须是 object")
        if component.component == "ChoicePicker":
            options = component.props.get("options")
            if not isinstance(options, (list, tuple)):
                raise A2UICatalogError(
                    "A2UI ChoicePicker.options 必须是数组")

    def validate_messages(
        self,
        messages: tuple[Mapping[str, object], ...],
    ) -> None:
        for message in messages:
            create = message.get("createSurface")
            if isinstance(create, Mapping):
                if str(create.get("catalogId") or "") != A2UI_BASIC_CATALOG_ID:
                    raise A2UICatalogError("createSurface catalog 未受信")
            update = message.get("updateComponents")
            if not isinstance(update, Mapping):
                continue
            components = update.get("components")
            if not isinstance(components, (list, tuple)):
                continue
            seen: set[str] = set()
            for raw in components:
                if not isinstance(raw, Mapping):
                    raise A2UICatalogError("A2UI component 必须是 object")
                component_id = str(raw.get("id") or "").strip()
                if not component_id or component_id in seen:
                    raise A2UICatalogError("A2UI component id 无效或重复")
                seen.add(component_id)
                name = str(raw.get("component") or "").strip()
                props = {
                    str(key): value
                    for key, value in raw.items()
                    if key not in {"id", "component"}
                }
                self.validate_component(
                    A2UIComponent(component_id, name, props))


class A2UIEventRenderer:
    """Project approvals, forms and result evidence into trusted A2UI."""

    def __init__(
        self,
        *,
        catalog: Optional[TrustedA2UICatalog] = None,
        redactor: Optional[SecretRedactor] = None,
    ) -> None:
        self.catalog = catalog or TrustedA2UICatalog()
        self.redactor = redactor

    def render(
        self,
        binding: ChannelBinding,
        event: SessionEvent,
    ) -> tuple[Mapping[str, object], ...]:
        del binding
        item = event.event
        surface: Optional[A2UISurface] = None
        if isinstance(item, ApprovalRequested):
            request_id = item.request_id or item.tool_call.id
            surface = _approval_surface(
                surface_id=f"approval-{_safe_id(request_id)}",
                title="需要审批",
                detail=self._text(item.reason),
                request_id=request_id,
                kind="approval",
            )
        elif isinstance(item, UserInputRequested):
            surface = _user_input_surface(
                surface_id=f"input-{_safe_id(item.request_id)}",
                prompt=self._text(item.prompt),
                request_id=item.request_id,
                options=tuple(self._text(option) for option in item.options),
                allow_free_text=item.allow_free_text,
            )
        elif isinstance(item, SideEffectConfirmationRequired):
            surface = _notice_surface(
                surface_id=f"effect-{_safe_id(item.effect_id)}",
                title="需要确认副作用",
                text=self._text(
                    item.reason or f"{item.resource}: {item.status}"),
                tone="warning",
            )
        elif isinstance(item, ArtifactLifecycleChanged):
            surface = _notice_surface(
                surface_id=f"artifact-{_safe_id(item.artifact_id)}",
                title=f"产物 {item.status}",
                text=self._text(
                    item.summary or item.uri or item.artifact_id),
                tone="success" if item.status == "ready" else "neutral",
            )
        elif isinstance(item, RunFinished):
            surface = _notice_surface(
                surface_id=f"task-{_safe_id(event.task_id)}-complete",
                title="任务完成",
                text=self._text(item.final_text or "任务已完成"),
                tone="success",
            )
        elif isinstance(item, RunFailed):
            surface = _notice_surface(
                surface_id=f"task-{_safe_id(event.task_id)}-failed",
                title="任务失败",
                text=self._text(item.detail or item.reason),
                tone="danger",
            )
        elif isinstance(item, RunCancelled):
            surface = _notice_surface(
                surface_id=f"task-{_safe_id(event.task_id)}-cancelled",
                title="任务已取消",
                text=self._text(item.reason or "任务已取消"),
                tone="warning",
            )
        elif isinstance(item, ProgressUpdated):
            text = item.message or item.milestone or item.stage
            if text:
                surface = _notice_surface(
                    surface_id=f"task-{_safe_id(event.task_id)}-progress",
                    title="任务进度",
                    text=self._text(text),
                    tone="neutral",
                )
        elif isinstance(item, TaskStateChanged):
            surface = _notice_surface(
                surface_id=f"task-{_safe_id(event.task_id)}-state",
                title="任务状态",
                text=self._text(item.reason or item.state),
                tone="neutral",
            )
        elif isinstance(item, PlanUpdated):
            surface = _plan_surface(event.task_id, item, self._text)
        if surface is None:
            return ()
        self.catalog.validate_surface(surface)
        return surface.to_messages()

    def _text(self, value: object) -> str:
        text = str(value or "")
        return self.redactor.redact(text) if self.redactor else text


def _approval_surface(
    *,
    surface_id: str,
    title: str,
    detail: str,
    request_id: str,
    kind: str,
) -> A2UISurface:
    components = (
        A2UIComponent("root", "Card", {
            "title": title,
            "description": detail,
            "children": ["actions"],
        }),
        A2UIComponent("actions", "Row", {
            "children": ["allow", "deny"],
            "gap": "small",
        }),
        A2UIComponent("allow", "Button", {
            "text": "允许",
            "variant": "primary",
            "action": {
                "name": "submit",
                "context": {
                    "kind": kind,
                    "requestId": request_id,
                    "decision": "allow",
                },
            },
        }),
        A2UIComponent("deny", "Button", {
            "text": "拒绝",
            "variant": "danger",
            "action": {
                "name": "submit",
                "context": {
                    "kind": kind,
                    "requestId": request_id,
                    "decision": "deny",
                },
            },
        }),
    )
    return A2UISurface(surface_id, "root", tuple(components))


def _user_input_surface(
    *,
    surface_id: str,
    prompt: str,
    request_id: str,
    options: tuple[str, ...],
    allow_free_text: bool,
) -> A2UISurface:
    components: list[A2UIComponent] = [
        A2UIComponent("root", "Card", {
            "title": "需要输入",
            "description": prompt,
            "children": ["form"],
        }),
    ]
    children: list[str] = []
    if options:
        components.append(A2UIComponent("choice", "ChoicePicker", {
            "name": "choice",
            "label": "选择一项",
            "options": list(options),
            "required": True,
        }))
        children.append("choice")
    if allow_free_text:
        components.append(A2UIComponent("text", "TextField", {
            "name": "text",
            "label": "输入内容",
            "required": not bool(options),
            "multiline": True,
        }))
        children.append("text")
    components.append(A2UIComponent("submit", "Button", {
        "text": "提交",
        "variant": "primary",
        "action": {
            "name": "submit",
            "context": {
                "kind": "user_input",
                "requestId": request_id,
            },
        },
    }))
    children.append("submit")
    components.append(A2UIComponent("form", "Column", {
        "children": children,
        "gap": "small",
    }))
    return A2UISurface(surface_id, "root", tuple(components))


def _notice_surface(
    *,
    surface_id: str,
    title: str,
    text: str,
    tone: str,
) -> A2UISurface:
    return A2UISurface(
        surface_id,
        "root",
        (
            A2UIComponent("root", "Card", {
                "title": title,
                "description": text,
                "tone": tone,
            }),
        ),
    )


def _plan_surface(
    task_id: str,
    event: PlanUpdated,
    text: Callable[[object], str],
) -> A2UISurface:
    components = [
        A2UIComponent("root", "Card", {
            "title": "执行计划",
            "description": text(event.explanation),
            "child": "items",
        }),
        A2UIComponent("items", "List", {
            "children": [
                f"item-{index}" for index in range(len(event.items))
            ],
            "ordered": True,
        }),
    ]
    for index, item in enumerate(event.items):
        status = (
            event.statuses[index]
            if index < len(event.statuses) else "pending")
        components.append(A2UIComponent(f"item-{index}", "Text", {
            "text": f"[{status}] {text(item)}",
            "variant": "body",
        }))
    return A2UISurface(
        f"task-{_safe_id(task_id)}-plan",
        "root",
        tuple(components),
    )


def _children(props: Mapping[str, object]) -> tuple[str, ...]:
    values = props.get("children")
    if not isinstance(values, (list, tuple)):
        value = props.get("child")
        return (str(value),) if value else ()
    return tuple(str(item) for item in values)


def _safe_id(value: object) -> str:
    normalized = re.sub(r"[^A-Za-z0-9_-]+", "-", str(value or "")).strip("-")
    return normalized[:80] or "surface"


__all__ = [
    "A2UICatalogError",
    "A2UIEventRenderer",
    "TrustedA2UICatalog",
]
