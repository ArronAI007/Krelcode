"""Anthropic prompt-cache breakpoint planning."""

from __future__ import annotations

import hashlib
from typing import Any, Dict, List, Tuple
from krelcode.core.context_usage import CacheSegmentSnapshot
from krelcode.core.tokens import estimate_text_tokens
from ..cache_planner import CACHE_BREAKPOINT_KIND_MESSAGES, CACHE_BREAKPOINT_KIND_SYSTEM, CACHE_BREAKPOINT_KIND_TOOLS, CACHE_BREAKPOINT_STABILITY_SESSION, CACHE_BREAKPOINT_STABILITY_STATIC, CACHE_BREAKPOINT_STABILITY_TURN, CacheBreakpointCandidate, CacheBreakpointPlan

def _wire_text(value: object) -> str:
    return value if isinstance(value, str) else str(value or "")


def _cache_breakpoint_candidates(
    payload: Dict[str, Any],
    *,
    stable_system_block_count: int,
) -> Tuple[CacheBreakpointCandidate, ...]:
    """Translate one final Anthropic wire request into ordered prefix candidates."""
    candidates: List[CacheBreakpointCandidate] = []
    cumulative_tokens = 0
    order = 0

    def append_candidate(
        *,
        candidate_id: str,
        kind: str,
        item_index: int,
        block_index: int,
        text: str,
        stability: str,
        anchor: bool,
        moving: bool,
    ) -> None:
        nonlocal cumulative_tokens, order
        tokens = estimate_text_tokens(text) if text else 0
        cumulative_tokens += tokens
        candidates.append(CacheBreakpointCandidate(
            id=candidate_id,
            kind=kind,
            order=order,
            item_index=item_index,
            block_index=block_index,
            cumulative_tokens=cumulative_tokens,
            incremental_tokens=tokens,
            chars=len(text),
            digest=hashlib.sha256(text.encode("utf-8")).hexdigest() if text else "",
            stability=stability,
            anchor=anchor,
            moving=moving,
        ))
        order += 1

    def accumulate_only(text: str) -> None:
        nonlocal cumulative_tokens
        cumulative_tokens += estimate_text_tokens(text) if text else 0

    tools = payload.get("tools")
    if isinstance(tools, list) and tools:
        append_candidate(
            candidate_id=f"tools:{len(tools) - 1}",
            kind=CACHE_BREAKPOINT_KIND_TOOLS,
            item_index=len(tools) - 1,
            block_index=-1,
            text=_wire_text(tools),
            stability=CACHE_BREAKPOINT_STABILITY_STATIC,
            anchor=True,
            moving=False,
        )

    system = payload.get("system")
    if isinstance(system, list):
        stable_limit = max(0, min(int(stable_system_block_count), len(system)))
        for index, block in enumerate(system[:stable_limit]):
            append_candidate(
                candidate_id=f"system:{index}",
                kind=CACHE_BREAKPOINT_KIND_SYSTEM,
                item_index=index,
                block_index=index,
                text=_wire_text(block),
                stability=CACHE_BREAKPOINT_STABILITY_STATIC,
                anchor=True,
                moving=False,
            )
        # Dynamic system blocks are never cache anchors, but they still sit in
        # the final wire prefix before messages. Include their tokens when
        # calculating message checkpoint positions and the cache threshold.
        for block in system[stable_limit:]:
            accumulate_only(_wire_text(block))

    messages = payload.get("messages")
    if isinstance(messages, list):
        last_index = len(messages) - 1
        for index, message in enumerate(messages):
            append_candidate(
                candidate_id=f"messages:{index}",
                kind=CACHE_BREAKPOINT_KIND_MESSAGES,
                item_index=index,
                block_index=-1,
                text=_wire_text(message),
                stability=(
                    CACHE_BREAKPOINT_STABILITY_TURN
                    if index == last_index
                    else CACHE_BREAKPOINT_STABILITY_SESSION
                ),
                anchor=False,
                moving=True,
            )
    return tuple(candidates)


def _apply_cache_breakpoints(
    payload: Dict[str, Any],
    plan: CacheBreakpointPlan,
) -> None:
    tools = payload.get("tools")
    system = payload.get("system")
    messages = payload.get("messages")
    for breakpoint in plan.breakpoints:
        if breakpoint.kind == CACHE_BREAKPOINT_KIND_TOOLS:
            if isinstance(tools, list) and 0 <= breakpoint.item_index < len(tools):
                target = tools[breakpoint.item_index]
                if isinstance(target, dict):
                    target["cache_control"] = {"type": "ephemeral"}
        elif breakpoint.kind == CACHE_BREAKPOINT_KIND_SYSTEM:
            if isinstance(system, list) and 0 <= breakpoint.item_index < len(system):
                target = system[breakpoint.item_index]
                if isinstance(target, dict):
                    target["cache_control"] = {"type": "ephemeral"}
        elif breakpoint.kind == CACHE_BREAKPOINT_KIND_MESSAGES:
            if (
                isinstance(messages, list)
                and 0 <= breakpoint.item_index < len(messages)
                and isinstance(messages[breakpoint.item_index], dict)
            ):
                _mark_last_block_cacheable(messages[breakpoint.item_index])


def _anthropic_cache_segments(
    payload: Dict[str, Any],
) -> Tuple[List[CacheSegmentSnapshot], int, str]:
    """Extract content-free attribution from every final wire breakpoint."""
    segments: List[CacheSegmentSnapshot] = []
    prefix_tokens = 0
    stable_chars = 0
    stable_hash = ""

    tools = payload.get("tools")
    if isinstance(tools, list):
        for index, item in enumerate(tools):
            text = _wire_text(item)
            prefix_tokens += estimate_text_tokens(text)
            if not isinstance(item, dict) or not item.get("cache_control"):
                continue
            segment_text = _wire_text(tools[:index + 1])
            segments.append(CacheSegmentSnapshot(
                id=f"tools:{index}",
                kind="tools",
                tokens=estimate_text_tokens(segment_text),
                chars=len(segment_text),
                digest=hashlib.sha256(
                    segment_text.encode("utf-8")).hexdigest(),
                cache_control=True,
                stability=CACHE_BREAKPOINT_STABILITY_STATIC,
                cumulative_tokens=prefix_tokens,
            ))

    system = payload.get("system")
    if isinstance(system, list):
        system_parts: List[str] = []
        for index, block in enumerate(system):
            text = _wire_text(block)
            prefix_tokens += estimate_text_tokens(text)
            if not isinstance(block, dict):
                continue
            block_text = str(block.get("text") or "")
            if block_text:
                system_parts.append(block_text)
            if not block.get("cache_control"):
                continue
            segment_text = "\n\n".join(system_parts)
            segment = CacheSegmentSnapshot(
                id=f"system:{index}",
                kind="system",
                tokens=estimate_text_tokens(segment_text),
                chars=len(segment_text),
                digest=hashlib.sha256(
                    segment_text.encode("utf-8")).hexdigest(),
                cache_control=True,
                stability=CACHE_BREAKPOINT_STABILITY_STATIC,
                cumulative_tokens=prefix_tokens,
            )
            segments.append(segment)
            stable_chars = segment.chars
            stable_hash = segment.digest

    messages = payload.get("messages")
    if isinstance(messages, list):
        for index, message in enumerate(messages):
            text = _wire_text(message)
            prefix_tokens += estimate_text_tokens(text)
            content = message.get("content") if isinstance(message, dict) else None
            marked = (
                isinstance(content, list) and content
                and isinstance(content[-1], dict)
                and bool(content[-1].get("cache_control"))
            )
            if not marked:
                continue
            segment_text = _wire_text(messages[:index + 1])
            segments.append(CacheSegmentSnapshot(
                id=f"messages:{index}",
                kind="messages",
                tokens=estimate_text_tokens(segment_text),
                chars=len(segment_text),
                digest=hashlib.sha256(
                    segment_text.encode("utf-8")).hexdigest(),
                cache_control=True,
                stability=(
                    CACHE_BREAKPOINT_STABILITY_TURN
                    if index == len(messages) - 1
                    else CACHE_BREAKPOINT_STABILITY_SESSION
                ),
                cumulative_tokens=prefix_tokens,
            ))
    return segments, stable_chars, stable_hash


def _mark_last_block_cacheable(wire_message: Dict[str, Any]) -> None:
    """给一条 wire 消息的最后一个 content block 打 cache_control 断点。"""
    content = wire_message.get("content")
    if isinstance(content, str):
        if not content:
            return
        wire_message["content"] = [{
            "type": "text", "text": content,
            "cache_control": {"type": "ephemeral"},
        }]
    elif isinstance(content, list) and content:
        last = content[-1]
        if isinstance(last, dict):
            last["cache_control"] = {"type": "ephemeral"}
