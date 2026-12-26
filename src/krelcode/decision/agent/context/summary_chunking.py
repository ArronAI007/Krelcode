"""待压缩区间的分块摘要（map → reduce）。

问题：``compact_render.render_messages(max_total_tokens=...)`` 从尾部往前挑选，
超限即 ``break``，并在头部插一行"[更早的 N 条消息已省略]"。也就是说，被压缩区间里
最老的那一段（常常是任务起因、用户最初的约束）在**进入摘要之前**就被丢掉。

本模块的保证：

* **覆盖 100%**：待压缩区间每条消息都落进某个块；省略数恒为 0。
* **块数有上限**（``MAX_CHUNKS``）：超限先做二级合并（reduce），不丢消息、不无限加调用。
* **降级可见**：某块摘要失败 → 该块降级为它的渲染文本（``status="degraded"``），
  整段仍然进入最终摘要，不会整块消失。
* **截断计数**：单条消息因 ``MAX_MESSAGE_RENDER_CHARS`` 被截断时按条计数。

最终产物仍是**一段渲染文本**，交给既有的结构化摘要路径（``build_summary_prompt`` →
``CompactSummary.from_model_json_text``）：provider 与前端无感。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import (
    Awaitable, Callable, Mapping, Optional, Sequence, Tuple,
)

from krelcode.core.messages import Message
from krelcode.core.redact import SecretRedactor
from krelcode.core.tokens import estimate_text_tokens
from krelcode.decision.llm.base import LLMProvider

from .compact_render import render_message
from krelcode.decision.agent.prompt.prompt_surface_contract import PromptSurfaceContract
from krelcode.decision.agent.prompt.prompt_surface_contract import PromptSurfaceResult

from .summary_request import run_summary_request

__all__ = [
    "CHUNK_SYSTEM_PROMPT",
    "MAX_CHUNKS",
    "ChunkPlan",
    "SummaryChunk",
    "SummaryCoverage",
    "SummaryModelState",
    "SummarySurface",
    "begin_compaction",
    "UsageSink",
    "bind_usage_sink",
    "plan_chunks",
    "render_compact_input",
    "request_structured_summary",
    "run_surface_request",
    "summary_usage_tokens",
]

#: 一次压缩最多发起多少个块摘要调用（超过则先二级合并）。
MAX_CHUNKS = 8
#: 单块摘要的最小预算，避免把块切得过碎（每次切块都多一次模型调用）。
MIN_CHUNK_TOKENS = 1_000
DEGRADED = "degraded"
OK = "ok"
DEGRADED_PREFIX = "[块摘要失败，以下为该块原始内容（未省略）] "

CHUNK_SYSTEM_PROMPT = """\
You compress ONE slice of a longer coding-agent conversation for a later merge step.
Return plain prose bullet points, no JSON, no markdown fences.

Rules:
- Preserve the user's original goal, explicit constraints and prohibitions verbatim
  when they appear in this slice.
- Keep file paths, commands, error messages and test statuses exact.
- Never invent facts that are not in this slice.
- Reply in the conversation's language. Be dense; no preamble.
"""

ChunkSummarizer = Callable[[str], Awaitable[str]]


class UsageSink:
    """块摘要的使用量出口。

    ``ContextManager`` 构造时就持有它（因此不必改构造签名），运行时由有账本的
    宿主绑定回调（``bind_usage_sink``）。没绑定时静默不记 —— 但绝不假装记过。
    """

    def __init__(self) -> None:
        self.callback: Optional[Callable[[dict[str, int]], None]] = None
        self.tokens = 0
        self._scope_start = 0

    def begin_scope(self) -> None:
        """标记一次压缩的开始：之后的 ``scope_tokens`` 只算这一次的消耗。"""
        self._scope_start = self.tokens

    @property
    def scope_tokens(self) -> int:
        return max(0, self.tokens - self._scope_start)

    def __call__(self, usage: Mapping[str, int]) -> None:
        self.tokens += int(usage.get("input_tokens") or 0) + int(
            usage.get("output_tokens") or 0)
        if self.callback is not None:
            self.callback(dict(usage))


class SummaryModelState:
    """本次进程内摘要实际用的模型（回退时原地更新，便于事件如实报告）。"""

    def __init__(
        self,
        provider: str = "",
        model: str = "",
        source: str = "main",
    ) -> None:
        self.provider = provider
        self.model = model
        self.source = source
        self.reason = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "provider": self.provider,
            "model": self.model,
            "source": self.source,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SummarySurface:
    """块摘要所需的模型侧依赖（由 ``ContextManager`` 注入）。"""

    llm: LLMProvider
    contract: PromptSurfaceContract
    redactor: Optional[SecretRedactor] = None
    prompt_surface_registry: object | None = None
    on_usage: UsageSink = field(default_factory=UsageSink)
    #: 便宜模型失败时的回退目标（主模型）；None 表示不回退
    fallback_llm: Optional[LLMProvider] = None
    state: SummaryModelState = field(default_factory=SummaryModelState)


@dataclass(frozen=True)
class SummaryChunk:
    """分块摘要的一段。``start``/``end`` 是待压缩消息的零基半开区间。"""

    index: int
    start: int
    end: int
    tokens: int
    status: str = OK
    text: str = ""

    @property
    def messages(self) -> int:
        return max(0, self.end - self.start)


@dataclass(frozen=True)
class SummaryCoverage:
    """覆盖事实（进报告与事件）。"""

    compactable: int
    covered: int
    omitted: int
    truncated: int
    chunks: int
    degraded: int = 0

    @property
    def complete(self) -> bool:
        return self.omitted == 0 and self.covered == self.compactable

    def as_dict(self) -> dict[str, int]:
        return {
            "compactable": self.compactable,
            "covered": self.covered,
            "omitted": self.omitted,
            "truncated": self.truncated,
            "chunks": self.chunks,
            "degraded": self.degraded,
        }


@dataclass(frozen=True)
class ChunkPlan:
    """切块结果；``render`` 逐块摘要后再按块序合并。"""

    chunks: Tuple[SummaryChunk, ...]
    truncated: int
    budget_tokens: int

    @property
    def compactable(self) -> int:
        return self.chunks[-1].end if self.chunks else 0

    def coverage(self, chunks: Sequence[SummaryChunk] = ()) -> SummaryCoverage:
        rendered = tuple(chunks) or self.chunks
        covered = sum(chunk.messages for chunk in rendered)
        return SummaryCoverage(
            compactable=self.compactable,
            covered=covered,
            # 切块不丢消息：块数上限靠二级合并解决，而不是省略
            omitted=max(0, self.compactable - covered),
            truncated=self.truncated,
            chunks=len(rendered),
            degraded=sum(1 for chunk in rendered if chunk.status == DEGRADED),
        )

    @property
    def fits(self) -> bool:
        """整段是否一次装得下（装得下就走零额外调用的直通路径）。"""
        return len(self.chunks) == 1 and self.chunks[0].tokens <= self.budget_tokens

    async def render(
        self,
        summarize: ChunkSummarizer,
        *,
        max_chunks: int = MAX_CHUNKS,
    ) -> Tuple[str, Tuple[SummaryChunk, ...]]:
        if self.fits:
            # 不超限：原样渲染（与历史行为一致，不多付模型调用）
            chunk = self.chunks[0]
            return chunk.text, (chunk,)
        mapped: Tuple[SummaryChunk, ...] = tuple([
            await _map_chunk(chunk, summarize) for chunk in self.chunks
        ])
        if len(mapped) <= max_chunks:
            return "\n\n".join(chunk.text for chunk in mapped), mapped
        reduced = await _reduce_chunks(mapped, summarize, max_chunks)
        return "\n\n".join(chunk.text for chunk in reduced), reduced


def plan_chunks(
    messages: Sequence[Message],
    *,
    budget_tokens: int,
    min_chunk_tokens: int = MIN_CHUNK_TOKENS,
) -> ChunkPlan:
    """把待压缩消息切成连续的块；每块至少 1 条消息（绝不丢消息）。"""
    budget = max(min_chunk_tokens, int(budget_tokens or 0))
    chunks: list[SummaryChunk] = []
    lines: list[str] = []
    truncated = 0
    start = 0
    tokens = 0
    index = 0
    for position, message in enumerate(messages):
        rendered, was_truncated = render_message(message)
        truncated += 1 if was_truncated else 0
        cost = estimate_text_tokens(rendered)
        if position > start and tokens + cost > budget:
            chunks.append(SummaryChunk(
                index=index, start=start, end=position, tokens=tokens,
                text="\n".join(lines)))
            index += 1
            start = position
            tokens = 0
            lines = []
        tokens += cost
        lines.append(rendered)
    if start < len(messages):
        chunks.append(SummaryChunk(
            index=index, start=start, end=len(messages), tokens=tokens,
            text="\n".join(lines)))
    return ChunkPlan(
        chunks=tuple(chunks), truncated=truncated, budget_tokens=budget)


async def render_compact_input(
    messages: Sequence[Message],
    *,
    budget_tokens: int,
    surface: SummarySurface,
) -> Tuple[str, SummaryCoverage]:
    """切块 → 逐块摘要 → 合并，返回（渲染文本，覆盖事实）。"""
    begin_compaction(surface)
    plan = plan_chunks(messages, budget_tokens=budget_tokens)
    if not plan.chunks:
        return "", plan.coverage()
    text, chunks = await plan.render(_surface_summarizer(surface))
    return text, plan.coverage(chunks)


def _surface_summarizer(surface: SummarySurface) -> ChunkSummarizer:
    async def summarize(rendered: str) -> str:
        primary = _primary_llm(surface)
        try:
            return await _digest_with(surface, primary, rendered)
        except Exception as exc:
            fallback = surface.fallback_llm
            if fallback is None or primary is fallback:
                raise
            # 回退必须可见：写清原因，事件里能看出"配置的模型挂了"
            surface.state.source = "fallback"
            surface.state.reason = _failure_reason(exc)
            return await _digest_with(surface, fallback, rendered)

    return summarize


async def run_surface_request(
    surface: SummarySurface,
    prompt: str,
    *,
    system_prompt: str,
) -> PromptSurfaceResult:
    """按 surface 的模型发起一次摘要请求；失败回退主模型一次（可见）。"""
    result: Optional[PromptSurfaceResult] = None
    failed: Optional[BaseException] = None
    primary = _primary_llm(surface)
    try:
        result = await _request_with(surface, primary, prompt, system_prompt)
        if not (result.ok and str(result.text or "").strip()):
            failed = RuntimeError(f"{result.status}: {result.error}")
    except Exception as exc:
        failed = exc
    if failed is None and result is not None:
        return result
    fallback = surface.fallback_llm
    if fallback is None or primary is fallback:
        if result is not None:
            # 没有回退目标：把失败结果交回调用方，按既有降级路径处理
            return result
        raise failed if failed is not None else RuntimeError("summary failed")

    surface.state.source = "fallback"
    surface.state.reason = _failure_reason(
        failed if failed is not None else RuntimeError("summary failed"))
    return await _request_with(surface, fallback, prompt, system_prompt)


async def _request_with(
    surface: SummarySurface,
    llm: LLMProvider,
    prompt: str,
    system_prompt: str,
) -> PromptSurfaceResult:
    return await run_summary_request(
        llm,
        prompt,
        system_prompt=system_prompt,
        contract=surface.contract,
        redactor=surface.redactor,
        prompt_surface_registry=surface.prompt_surface_registry,
        on_usage=surface.on_usage,
    )


async def _digest_with(
    surface: SummarySurface,
    llm: LLMProvider,
    rendered: str,
) -> str:
    result = await _request_with(surface, llm, rendered, CHUNK_SYSTEM_PROMPT)
    text = str(result.text or "").strip()
    if not result.ok or not text:
        raise RuntimeError(
            f"chunk summary failed: {result.status or 'empty'}"
            f": {result.error}")
    return text


async def request_structured_summary(
    surface: SummarySurface,
    prompt: str,
    *,
    system_prompt: str,
    parse: Callable[[str], object],
) -> Tuple[PromptSurfaceResult, object]:
    """请求 + 解析结构化摘要；解析失败时回退主模型重试一次（spec 边界情况）。

    返回 ``(最后一次的 surface 结果, 解析出的对象或 None)``。
    """
    result = await run_surface_request(
        surface, prompt, system_prompt=system_prompt)
    parsed = _parse_or_none(result, parse)
    if parsed is not None:
        return result, parsed
    fallback = surface.fallback_llm
    if fallback is None or _primary_llm(surface) is fallback:
        return result, None
    # 模型能返回文本但结构不合法：换主模型再试一次，仍失败才降级
    surface.state.source = "fallback"
    surface.state.reason = (
        "parse" if result.ok and str(result.text or "").strip()
        else surface.state.reason or "error")
    retry = await _request_with(surface, fallback, prompt, system_prompt)
    return retry, _parse_or_none(retry, parse)


def _parse_or_none(
    result: PromptSurfaceResult,
    parse: Callable[[str], object],
) -> object:
    text = str(result.text or "").strip()
    if not result.ok or not text:
        return None
    try:
        return parse(text)
    except Exception:
        return None


def begin_compaction(surface: object) -> None:
    """一次压缩的边界：重置 token 作用域、回退粘性与回退原因。

    必须在**压缩入口**调用（不只是摘要路径）：只驱逐的压缩同样会 emit
    ``ContextCompressed``，若不打点就会把上一次摘要的消耗报成这一轮的。
    """
    if not isinstance(surface, SummarySurface):
        return
    surface.on_usage.begin_scope()
    if surface.state.source == "fallback":
        surface.state.source = (
            "configured" if surface.fallback_llm is not None else "main")
    surface.state.reason = ""


def _primary_llm(surface: SummarySurface) -> LLMProvider:
    """已回退过就直接用主模型，避免每块都先失败一次。"""
    if surface.state.source == "fallback" and surface.fallback_llm is not None:
        return surface.fallback_llm
    return surface.llm


def _failure_reason(exc: BaseException) -> str:
    """把异常收敛成可展示的原因码（不带正文，避免泄露密钥）。"""
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    for key in ("auth", "unauthorized", "invalid_api_key", "forbidden"):
        if key in text or key in name:
            return "auth"
    for key in ("not found", "not_found", "does not exist", "unknown model"):
        if key in text:
            return "not_found"
    if "timeout" in text or "timeout" in name:
        return "timeout"
    if "empty" in text:
        return "empty"
    if "parse" in text or "json" in text:
        return "parse"
    return "error"


async def _map_chunk(
    chunk: SummaryChunk,
    summarize: ChunkSummarizer,
) -> SummaryChunk:
    try:
        text = await summarize(chunk.text)
    except Exception:
        # 降级：保留该块原始渲染内容（不丢消息，且可见）
        text = f"{DEGRADED_PREFIX}{chunk.text}"
        return SummaryChunk(
            index=chunk.index, start=chunk.start, end=chunk.end,
            tokens=chunk.tokens, status=DEGRADED, text=text)
    return SummaryChunk(
        index=chunk.index, start=chunk.start, end=chunk.end,
        tokens=chunk.tokens, status=OK, text=text)


async def _reduce_chunks(
    chunks: Tuple[SummaryChunk, ...],
    summarize: ChunkSummarizer,
    max_chunks: int,
) -> Tuple[SummaryChunk, ...]:
    """块数超限时的二级合并：按序分成 ≤max_chunks 组，各组再摘要一次。"""
    group_size = _ceil_div(len(chunks), max(1, max_chunks))
    reduced: list[SummaryChunk] = []
    for index, offset in enumerate(range(0, len(chunks), group_size)):
        group = chunks[offset:offset + group_size]
        joined = "\n\n".join(chunk.text for chunk in group)
        degraded = any(chunk.status == DEGRADED for chunk in group)
        try:
            text = await summarize(joined)
            status = DEGRADED if degraded else OK
        except Exception:
            text = f"{DEGRADED_PREFIX}{joined}"
            status = DEGRADED
        reduced.append(SummaryChunk(
            index=index,
            start=group[0].start,
            end=group[-1].end,
            tokens=sum(chunk.tokens for chunk in group),
            status=status,
            text=text,
        ))
    return tuple(reduced)


def bind_usage_sink(
    surface: object,
    ledger: object,
) -> None:
    """把块摘要的使用量接到宿主预算账本（FR-009：分块不得绕过预算门）。"""
    sink = getattr(surface, "on_usage", None)
    record = getattr(ledger, "record_llm_usage", None)
    if not isinstance(sink, UsageSink) or not callable(record):
        return

    def callback(usage: dict[str, int]) -> None:
        record(usage)

    sink.callback = callback


def summary_usage_tokens(surface: object) -> int:
    """本次进程内块摘要累计消耗的 token（可观测）。"""
    sink = getattr(surface, "on_usage", None)
    return int(getattr(sink, "tokens", 0) or 0)


def _ceil_div(value: int, divisor: int) -> int:
    return -(-value // divisor)
