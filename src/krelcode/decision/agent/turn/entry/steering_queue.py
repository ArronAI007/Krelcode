"""Priority-aware steering queue with durable directive supersession."""

from __future__ import annotations

import asyncio
import heapq
from dataclasses import dataclass, field
from itertools import count
from typing import Iterator

from krelcode.contracts.directives import DirectivePriority, TaskDirective
from krelcode.core.messages import SteeringInput


@dataclass(order=True)
class _QueuedSteering:
    priority: int
    directive_sequence: int
    insertion_order: int
    item: SteeringInput | str = field(compare=False)


class SteeringQueue:
    """Queue consumed only by the Loop safe point.

    Higher-priority directives are returned first. Directives with the same
    priority keep their durable sequence order, while legacy text steering is
    treated as HIGH priority.
    """

    def __init__(self) -> None:
        self._heap: list[_QueuedSteering] = []
        self._orders: Iterator[int] = count(1)
        self._directive_ids: set[str] = set()

    def put_nowait(self, item: SteeringInput | str) -> None:
        directive = _directive_of(item)
        if directive is not None:
            superseded = set(directive.supersedes)
            if superseded:
                self._heap = [
                    queued for queued in self._heap
                    if _directive_id(queued.item) not in superseded
                ]
                heapq.heapify(self._heap)
                self._directive_ids.difference_update(superseded)
            if directive.directive_id in self._directive_ids:
                self._heap = [
                    queued for queued in self._heap
                    if _directive_id(queued.item) != directive.directive_id
                ]
                heapq.heapify(self._heap)
            self._directive_ids.add(directive.directive_id)
        heapq.heappush(self._heap, _QueuedSteering(
            priority=_priority_rank(
                directive.priority if directive is not None
                else DirectivePriority.HIGH),
            directive_sequence=(
                directive.sequence if directive is not None else 0),
            insertion_order=next(self._orders),
            item=item,
        ))

    def get_nowait(self) -> SteeringInput | str:
        if not self._heap:
            raise asyncio.QueueEmpty
        queued = heapq.heappop(self._heap)
        directive_id = _directive_id(queued.item)
        if directive_id:
            self._directive_ids.discard(directive_id)
        return queued.item

    def empty(self) -> bool:
        return not self._heap

    def qsize(self) -> int:
        return len(self._heap)

    def pending_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._directive_ids))


def _directive_of(item: SteeringInput | str) -> TaskDirective | None:
    if not isinstance(item, SteeringInput):
        return None
    raw = item.directive
    if isinstance(raw, TaskDirective):
        return raw
    if isinstance(raw, dict):
        return TaskDirective.from_mapping(raw)
    return None


def _directive_id(item: SteeringInput | str) -> str:
    directive = _directive_of(item)
    return directive.directive_id if directive is not None else ""


def _priority_rank(priority: DirectivePriority | str) -> int:
    normalized = DirectivePriority(priority)
    return {
        DirectivePriority.URGENT: 0,
        DirectivePriority.HIGH: 1,
        DirectivePriority.NORMAL: 2,
    }[normalized]


__all__ = ["SteeringQueue"]
