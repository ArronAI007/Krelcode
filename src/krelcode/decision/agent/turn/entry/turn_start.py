"""Fail-closed preparation after a turn has been announced as running."""

from __future__ import annotations

import asyncio
from typing import Any, Sequence

from krelcode.decision.agent.turn.assemble.contract_gate import preflight_agent_contract
from krelcode.decision.agent.turn.assemble.media_turn import ingest_user_images_for_turn
from krelcode.contracts.loop import LoopTerminationReason
from krelcode.core.events import QueryPhaseChanged
from krelcode.core.messages import ImageRef


async def prepare_started_turn(
    host: Any,
    runner: Any,
    user_input: str,
    images: Sequence[ImageRef],
) -> None:
    """Run pre-loop preparation with a terminal failure on every exception."""
    try:
        if host.agent_contract is not None:
            await preflight_agent_contract(
                host.tool_context,
                host.agent_contract,
                host.dependencies.control_plane,
                host._emit,
            )
        await host._emit(QueryPhaseChanged(
            "awaiting_model", "等待模型响应"))
        await host.run_lifecycle_hook(
            "user_prompt_submit",
            {"prompt": user_input[:12_000]},
        )
        await ingest_user_images_for_turn(host, user_input, images)
    except asyncio.CancelledError:
        await runner._cancel_turn()
        raise
    except Exception as exc:
        await runner._fail(
            LoopTerminationReason.FAILED,
            f"{type(exc).__name__}: {exc}",
            source="turn_start",
            exception=exc,
        )
        raise AssertionError("turn startup failure did not terminate")


__all__ = ["prepare_started_turn"]
