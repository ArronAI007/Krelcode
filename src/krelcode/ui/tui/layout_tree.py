"""A small component tree with stack, scroll, clipping and hitboxes."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional, Protocol, Sequence, Union

from .graphemes import clip_columns, display_width


class LayoutComponent(Protocol):
    def render(self, width: int) -> list[str]: ...

    def invalidate(self) -> None: ...


@dataclass(frozen=True)
class LayoutRect:
    x: int
    y: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    def contains(self, x: int, y: int) -> bool:
        return self.x <= x < self.right and self.y <= y < self.bottom


@dataclass
class LayoutBox:
    component: LayoutComponent
    rect: LayoutRect
    clip: LayoutRect
    children: list["LayoutBox"] = field(default_factory=list)
    lines: tuple[str, ...] = ()
    line_offset: int = 0


@dataclass(frozen=True)
class LayoutFrame:
    width: int
    height: int
    root: LayoutBox
    lines: tuple[str, ...]

    def flatten(self) -> tuple[LayoutBox, ...]:
        boxes: list[LayoutBox] = []

        def visit(box: LayoutBox) -> None:
            boxes.append(box)
            for child in box.children:
                visit(child)

        visit(self.root)
        return tuple(boxes)

    def locate(self, component: LayoutComponent) -> Optional[LayoutBox]:
        return next(
            (box for box in self.flatten()
             if box.component is component),
            None,
        )

    def hit_test(self, x: int, y: int) -> Optional[LayoutBox]:
        matches = [
            box for box in self.flatten()
            if box.rect.contains(x, y) and box.clip.contains(x, y)
        ]
        return max(matches, key=lambda box: len(box.children) * -1) if matches else None


class LayoutRenderCache:
    """Identity-keyed component render cache, split by requested width."""

    def __init__(self) -> None:
        self._entries: dict[
            int,
            tuple[LayoutComponent, dict[int, tuple[str, ...]]],
        ] = {}

    def render(
        self, component: LayoutComponent, width: int,
    ) -> tuple[str, ...]:
        key = id(component)
        cached = self._entries.get(key)
        if cached is None or cached[0] is not component:
            cached = (component, {})
            self._entries[key] = cached
        width_key = max(1, width)
        lines = cached[1].get(width_key)
        if lines is None:
            lines = tuple(component.render(width_key))
            cached[1][width_key] = lines
        return lines

    def invalidate(self, component: Optional[LayoutComponent] = None) -> None:
        if component is None:
            self._entries.clear()
            return
        self._entries.pop(id(component), None)


@dataclass(frozen=True)
class StackEntry:
    component: LayoutComponent
    basis: Optional[int] = None
    grow: int = 0
    shrink: int = 1
    min_size: int = 0
    max_size: Optional[int] = None
    visible: Optional[Callable[[int, int], bool]] = None


StackChild = Union[LayoutComponent, StackEntry]


def _entry(child: StackChild) -> StackEntry:
    return child if isinstance(child, StackEntry) else StackEntry(child)


def _clamp_size(size: int, entry: StackEntry) -> int:
    minimum = max(0, entry.min_size)
    maximum = (
        1 << 60 if entry.max_size is None
        else max(minimum, entry.max_size)
    )
    return max(minimum, min(maximum, max(0, size)))


def _allocate_sizes(
    entries: Sequence[StackEntry],
    intrinsic: Sequence[int],
    available: Optional[int],
    gap: int,
) -> list[int]:
    sizes = [
        _clamp_size(
            intrinsic[index] if entry.basis is None else entry.basis,
            entry,
        )
        for index, entry in enumerate(entries)
    ]
    if available is None:
        return sizes
    content = max(0, available - max(0, len(entries) - 1) * gap)
    total = sum(sizes)
    if total == content:
        return sizes
    growing = total < content
    remaining = abs(content - total)
    while remaining > 0:
        indices = [
            index for index, entry in enumerate(entries)
            if (
                entry.grow > 0 and sizes[index] < (
                    entry.max_size if entry.max_size is not None else 1 << 60)
                if growing
                else entry.shrink > 0 and sizes[index] > entry.min_size
            )
        ]
        if not indices:
            break
        weights = [
            (
                entries[index].grow
                if growing
                else entries[index].shrink * max(1, sizes[index])
            )
            for index in indices
        ]
        weight_total = sum(weights)
        distributed = 0
        for index, weight in zip(indices, weights):
            proposed = max(1, remaining * weight // max(1, weight_total))
            maximum = entries[index].max_size
            capacity = (
                (
                    maximum - sizes[index]
                    if maximum is not None else proposed
                )
                if growing
                else sizes[index] - entries[index].min_size
            )
            delta = min(remaining, proposed, max(0, capacity))
            if delta <= 0:
                continue
            sizes[index] += delta if growing else -delta
            remaining -= delta
            distributed += delta
        if distributed == 0:
            break
    return sizes


class VStack:
    def __init__(
        self,
        children: Iterable[StackChild] = (),
        *,
        gap: int = 0,
        align: str = "stretch",
    ) -> None:
        self.entries = [_entry(child) for child in children]
        self.gap = max(0, gap)
        self.align = align

    def add(self, child: StackChild) -> None:
        self.entries.append(_entry(child))

    def clear(self) -> None:
        self.entries.clear()

    def invalidate(self) -> None:
        for entry in self.entries:
            entry.component.invalidate()

    def render(self, width: int) -> list[str]:
        return list(render_layout(self, width).lines)


class HStack(VStack):
    def __init__(
        self,
        children: Iterable[StackChild] = (),
        *,
        gap: int = 0,
        align: str = "start",
    ) -> None:
        super().__init__(children, gap=gap, align=align)


class ScrollView:
    def __init__(
        self,
        child: LayoutComponent,
        *,
        follow_end: bool = False,
        primary: bool = False,
    ) -> None:
        self.child = child
        self.follow_end = follow_end
        self.primary = primary
        self.scroll_top = 0
        self.content_height = 0
        self.viewport_height = 0

    def invalidate(self) -> None:
        self.child.invalidate()

    def render(self, width: int) -> list[str]:
        frame = render_layout(
            self, width, self.viewport_height or None)
        return list(frame.lines)

    def scroll_by(self, lines: int) -> int:
        maximum = max(0, self.content_height - self.viewport_height)
        next_top = max(0, min(maximum, self.scroll_top + lines))
        moved = next_top - self.scroll_top
        self.scroll_top = next_top
        return lines - moved

    def scroll_to_start(self) -> None:
        self.scroll_top = 0

    def scroll_to_end(self) -> None:
        self.scroll_top = max(
            0, self.content_height - self.viewport_height)


@dataclass
class _Context:
    viewport_width: int
    viewport_height: int
    cache: LayoutRenderCache


def _intersect(first: LayoutRect, second: LayoutRect) -> LayoutRect:
    x = max(first.x, second.x)
    y = max(first.y, second.y)
    right = min(first.right, second.right)
    bottom = min(first.bottom, second.bottom)
    return LayoutRect(x, y, max(0, right - x), max(0, bottom - y))


def _visible_entries(
    entries: Sequence[StackEntry],
    width: int,
    height: int,
) -> list[StackEntry]:
    return [
        entry for entry in entries
        if entry.visible is None or entry.visible(width, height)
    ]


def _natural_height(
    context: _Context,
    entries: Sequence[StackEntry],
    width: int,
    gap: int,
) -> int:
    heights = [
        entry.basis if entry.basis is not None
        else len(context.cache.render(entry.component, width))
        for entry in entries
    ]
    return sum(heights) + max(0, len(entries) - 1) * gap


def _natural_width(
    context: _Context,
    entries: Sequence[StackEntry],
    width: int,
) -> int:
    widths: list[int] = []
    for entry in entries:
        if entry.basis is not None:
            widths.append(entry.basis)
            continue
        lines = context.cache.render(entry.component, width)
        widths.append(max((display_width(line) for line in lines), default=0))
    return max(widths, default=0)


def _layout_leaf(
    component: LayoutComponent,
    x: int,
    y: int,
    width: int,
    height: Optional[int],
    clip: LayoutRect,
    context: _Context,
) -> LayoutBox:
    lines = context.cache.render(component, width)
    allocated = len(lines) if height is None else max(0, height)
    rect = LayoutRect(x, y, width, allocated)
    return LayoutBox(
        component=component,
        rect=rect,
        clip=_intersect(clip, rect),
        lines=lines,
    )


def _layout_scroll(
    scroll: ScrollView,
    x: int,
    y: int,
    width: int,
    height: Optional[int],
    clip: LayoutRect,
    context: _Context,
) -> LayoutBox:
    child = _layout_component(
        scroll.child, x, y, width, None, clip, context)
    content_height = child.rect.height
    viewport_height = content_height if height is None else max(0, height)
    scroll.content_height = content_height
    scroll.viewport_height = viewport_height
    if scroll.follow_end:
        scroll.scroll_to_end()
    else:
        scroll.scroll_top = max(
            0,
            min(max(0, content_height - viewport_height), scroll.scroll_top),
        )
    child.rect = LayoutRect(
        x, y - scroll.scroll_top, width, content_height)
    rect = LayoutRect(x, y, width, viewport_height)
    viewport_clip = _intersect(clip, rect)
    child.clip = _intersect(viewport_clip, child.rect)
    return LayoutBox(
        component=scroll,
        rect=rect,
        clip=viewport_clip,
        children=[child],
    )


def _layout_stack(
    stack: VStack,
    horizontal: bool,
    x: int,
    y: int,
    width: int,
    height: Optional[int],
    clip: LayoutRect,
    context: _Context,
) -> LayoutBox:
    entries = _visible_entries(
        stack.entries, context.viewport_width, context.viewport_height)
    gap = stack.gap
    if horizontal:
        natural_width = _natural_width(context, entries, width)
        allocated_width = (
            natural_width if width is None else max(1, width))
        intrinsic = [
            entry.basis if entry.basis is not None
            else max(
                (
                    display_width(line)
                    for line in context.cache.render(entry.component, width)
                ),
                default=0,
            )
            for entry in entries
        ]
        sizes = _allocate_sizes(entries, intrinsic, allocated_width, gap)
        child_heights = [
            len(context.cache.render(
                entry.component, max(1, sizes[index])))
            for index, entry in enumerate(entries)
        ]
        allocated_height = (
            max(child_heights, default=0)
            if height is None else max(0, height)
        )
        rect = LayoutRect(x, y, allocated_width, allocated_height)
        box = LayoutBox(stack, rect, _intersect(clip, rect))
        cursor = x
        for index, entry in enumerate(entries):
            child_height = min(allocated_height, child_heights[index])
            child_y = y
            if stack.align == "center":
                child_y += (allocated_height - child_height) // 2
            elif stack.align == "end":
                child_y += allocated_height - child_height
            box.children.append(_layout_component(
                entry.component,
                cursor,
                child_y,
                max(1, sizes[index]),
                child_height,
                box.clip,
                context,
            ))
            cursor += sizes[index] + gap
        return box

    intrinsic = [
        entry.basis if entry.basis is not None
        else len(context.cache.render(entry.component, width))
        for entry in entries
    ]
    available = (
        _natural_height(context, entries, width, gap)
        if height is None else max(0, height)
    )
    sizes = _allocate_sizes(entries, intrinsic, available, gap)
    rect = LayoutRect(x, y, width, available)
    box = LayoutBox(stack, rect, _intersect(clip, rect))
    cursor = y
    for entry, size in zip(entries, sizes):
        box.children.append(_layout_component(
            entry.component, x, cursor, width, size, box.clip, context,
        ))
        cursor += size + gap
    return box


def _layout_component(
    component: LayoutComponent,
    x: int,
    y: int,
    width: int,
    height: Optional[int],
    clip: LayoutRect,
    context: _Context,
) -> LayoutBox:
    safe_width = max(1, width)
    if isinstance(component, ScrollView):
        return _layout_scroll(
            component, x, y, safe_width, height, clip, context)
    if isinstance(component, HStack):
        return _layout_stack(
            component, True, x, y, safe_width, height, clip, context)
    if isinstance(component, VStack):
        return _layout_stack(
            component, False, x, y, safe_width, height, clip, context)
    return _layout_leaf(
        component, x, y, safe_width, height, clip, context)


def _write_at(
    screen: list[str],
    row: int,
    x: int,
    text: str,
    width: int,
    total_width: int,
) -> None:
    width = min(width, max(0, total_width - x))
    if row < 0 or row >= len(screen) or width <= 0:
        return
    base = screen[row]
    base_width = display_width(base)
    if base_width < x:
        base += " " * (x - base_width)
    screen[row] = base + clip_columns(text, 0, width)


def _paint(box: LayoutBox, screen: list[str], total_width: int) -> None:
    if box.children:
        for child in box.children:
            _paint(child, screen, total_width)
        return
    first = max(box.rect.y, box.clip.y, 0)
    last = min(
        box.rect.bottom, box.clip.bottom, len(screen))
    source_x = max(0, box.clip.x - box.rect.x)
    visible_width = max(0, min(
        box.rect.width - source_x,
        box.clip.right - max(box.rect.x, box.clip.x),
    ))
    for row in range(first, last):
        source_index = box.line_offset + row - box.rect.y
        if source_index < 0 or source_index >= len(box.lines):
            continue
        target_x = max(box.rect.x, box.clip.x, 0)
        _write_at(
            screen,
            row,
            target_x,
            clip_columns(box.lines[source_index], source_x, visible_width),
            visible_width,
            total_width,
        )


def render_layout(
    root: LayoutComponent,
    width: int,
    height: Optional[int] = None,
    *,
    cache: Optional[LayoutRenderCache] = None,
) -> LayoutFrame:
    safe_width = max(1, width)
    if (
        height is None
        and isinstance(root, VStack)
        and not isinstance(root, HStack)
    ):
        active_cache = cache or LayoutRenderCache()
        entries = [
            entry for entry in root.entries
            if entry.visible is None
            or entry.visible(safe_width, 1 << 20)
        ]
        children: list[LayoutBox] = []
        screen: list[str] = []
        cursor = 0
        for index, entry in enumerate(entries):
            lines = active_cache.render(entry.component, safe_width)
            rect = LayoutRect(0, cursor, safe_width, len(lines))
            children.append(LayoutBox(
                component=entry.component,
                rect=rect,
                clip=rect,
                lines=lines,
            ))
            screen.extend(lines)
            cursor += len(lines)
            if root.gap and index < len(entries) - 1:
                screen.extend("" for _ in range(root.gap))
                cursor += root.gap
        root_rect = LayoutRect(0, 0, safe_width, cursor)
        root_box = LayoutBox(
            component=root,
            rect=root_rect,
            clip=root_rect,
            children=children,
        )
        return LayoutFrame(
            width=safe_width,
            height=len(screen),
            root=root_box,
            lines=tuple(screen),
        )
    safe_height = (
        None if height is None else max(0, height)
    )
    viewport_height = (
        max(1, safe_height or 1)
        if safe_height is not None else 1 << 20
    )
    context = _Context(
        viewport_width=safe_width,
        viewport_height=viewport_height,
        cache=cache or LayoutRenderCache(),
    )
    root_clip = LayoutRect(
        0,
        0,
        safe_width,
        safe_height if safe_height is not None else 1 << 20,
    )
    box = _layout_component(
        root, 0, 0, safe_width, safe_height, root_clip, context)
    frame_height = box.rect.height if safe_height is None else safe_height
    screen = [""] * max(0, frame_height)
    _paint(box, screen, safe_width)
    return LayoutFrame(
        width=safe_width,
        height=frame_height,
        root=box,
        lines=tuple(screen),
    )


__all__ = [
    "HStack",
    "LayoutBox",
    "LayoutComponent",
    "LayoutFrame",
    "LayoutRect",
    "LayoutRenderCache",
    "ScrollView",
    "StackChild",
    "StackEntry",
    "VStack",
    "render_layout",
]
