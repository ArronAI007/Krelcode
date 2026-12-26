"""Bounded, retrying auxiliary request used by structured compaction."""

from __future__ import annotations

import asyncio
from typing import Callable, Mapping, Optional

from krelcode.core.messages import Message
from krelcode.core.redact import SecretRedactor
from krelcode.decision.llm.base import LLMProvider
from krelcode.decision.llm.cache_policy import collect_without_cache
from krelcode.decision.agent.prompt.prompt_surface_contract import PromptSurfaceExecutor, PromptSurfaceResult, observe_surface_result
from krelcode.contracts.prompt_surface import PromptSurfaceContract, SurfaceObserver

SUMMARY_SYSTEM_PROMPT = """\
You are the structured compact engine for a coding agent. Return exactly one
JSON object, with no markdown prose, matching this schema:
{
  "goal": "current user goal",
  "completed": ["work that is already finished and should not be repeated"],
  "decisions": ["durable decisions"],
  "files": [{"path": "relative/path", "status": "created|modified|read|touched", "note": "why it matters"}],
  "tests": [{"name": "test command or check", "status": "passed|failed|skipped|unknown", "detail": "exit/result detail"}],
  "open_issues": ["unfinished work or blockers"],
  "next_steps": ["concrete next actions"],
  "critical_constraints": ["requirements, boundaries, or risks that must not be violated"]
}
Merge the previous summary with the new completed turns. Never drop an old
completed item, constraint, decision, file, test status, goal, or open issue
unless the new evidence explicitly resolves or supersedes it. Keep paths and
test status exact. Reply in the conversation's language. All fields are
required; use empty arrays when unknown. Do not add version or any other field.
"""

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
    on_usage: Optional[Callable[[Mapping[str, int]], None]] = None,
) -> PromptSurfaceResult:
    async def run_surface(safe_prompt: object) -> str:
        finished = await collect_without_cache(
            llm,
            [Message.system(system_prompt),
             Message.user(str(safe_prompt))],
        )
        if on_usage is not None and finished.usage:
            on_usage(dict(finished.usage))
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
    "SUMMARY_SYSTEM_PROMPT",
    "SUMMARY_RETRY_DELAY_SECONDS",
    "build_summary_prompt",
    "run_summary_request",
]
