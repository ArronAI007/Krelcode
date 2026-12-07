"""Bounded, retrying auxiliary request used by structured compaction."""

from __future__ import annotations

import asyncio
from typing import Callable, Optional

from krelcode.core.messages import Message
from krelcode.core.redact import SecretRedactor
from krelcode.llm.base import LLMProvider
from krelcode.llm.cache_policy import collect_without_cache
from krelcode.agent.prompt.prompt_surface_contract import (
    PromptSurfaceExecutor,
    PromptSurfaceResult,
    observe_surface_result,
)
from krelcode.contracts.prompt_surface import PromptSurfaceContract, SurfaceObserver

SUMMARY_RETRY_ATTEMPTS = 2
SUMMARY_RETRY_DELAY_SECONDS = 0.5


def build_summary_prompt(
    *,
    previous_json: str,
    working_text: str,
    focus: str,
    rendered: str,
) -> str:
    return (
        "<previous_summary>" + previous_json + "</previous_summary>\n"
        "<working_context>" + working_text + "</working_context>\n"
        + (f"<focus>{str(focus).strip()}</focus>\n"
           if str(focus).strip() else "")
        + "<conversation_to_compact>\n" + rendered
        + "\n</conversation_to_compact>"
    )


async def run_summary_request(
    llm: LLMProvider,
    prompt: str,
    *,
    system_prompt: str,
    contract: PromptSurfaceContract,
    redactor: Optional[SecretRedactor],
    prompt_surface_registry: object | None,
    observer: Optional[SurfaceObserver] = None,
    attempts: int = SUMMARY_RETRY_ATTEMPTS,
    retry_delay: float = SUMMARY_RETRY_DELAY_SECONDS,
) -> PromptSurfaceResult:
    async def run_surface(safe_prompt: object) -> str:
        finished = await collect_without_cache(
            llm,
            [Message.system(system_prompt),
             Message.user(str(safe_prompt))],
        )
        return str(finished.message.content or "")

    def observe(_surface_id: str, result: PromptSurfaceResult) -> None:
        observe_surface_result(prompt_surface_registry, result)
        if observer is not None:
            observer(_surface_id, result)

    result: Optional[PromptSurfaceResult] = None
    for attempt in range(max(1, int(attempts))):
        result = await PromptSurfaceExecutor().execute(
            "aux:compact",
            contract,
            prompt,
            run_surface,
            redactor=redactor,
            observer=observe,
        )
        if result.status not in {"error", "timeout"}:
            break
        if attempt + 1 < max(1, int(attempts)):
            await asyncio.sleep(max(0.0, retry_delay) * (attempt + 1))
    if result is None:
        raise RuntimeError("summary surface produced no result")
    return result


__all__ = [
    "SUMMARY_RETRY_ATTEMPTS",
    "SUMMARY_RETRY_DELAY_SECONDS",
    "build_summary_prompt",
    "run_summary_request",
]
