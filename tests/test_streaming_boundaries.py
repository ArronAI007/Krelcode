"""Stream timing, SSE limits, termination and retention boundaries."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Sequence

import pytest
from fakes import FakeTransport, sse

from krelcode.contracts.gateway_request import GatewayContext
from krelcode.core.messages import Message
from krelcode.scheduling.gateway.llm import LLMGateway
from krelcode.scheduling.gateway.metrics import InMemoryGatewayMetrics
from krelcode.scheduling.gateway.quota import InMemoryGatewayQuota
from krelcode.decision.llm.base import EvidenceChannel, LLMEvent, ProviderCapabilities, StreamFinished, TextDelta, ToolSpec
from krelcode.decision.llm.providers.anthropic import AnthropicProvider
from krelcode.decision.llm.providers.gemini import GeminiProvider
from krelcode.decision.llm.providers.openai import OpenAIProvider
from krelcode.decision.llm.streaming import ContentAccumulator, ContentRetentionMode, ContentRetentionPolicy, LLMStreamProtocolError, LLMStreamTruncatedError, SSEParseLimits, StreamDeadlineExceeded, StreamTermination, StreamTimingEvent, StreamTimingPhase, use_stream_controls
from krelcode.decision.llm.transport import SSEData, sse_data_events_measured
from krelcode.decision.llm.error_policy import classify_llm_error


class StreamProvider:
    def __init__(self, *, cancel_after_text: bool = False) -> None:
        self.name = "stream"
        self.model = "stream-model"
        self.capabilities = ProviderCapabilities()
        self.cancel_after_text = cancel_after_text
        self.closed = False

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec] | None = None,
        *,
        evidence: EvidenceChannel | None = None,
    ) -> AsyncIterator[LLMEvent]:
        yield StreamTimingEvent(
            StreamTimingPhase.RESPONSE_HEADERS, time.time())
        yield StreamTimingEvent(
            StreamTimingPhase.FIRST_BYTE, time.time())
        yield TextDelta("hello")
        if self.cancel_after_text:
            try:
                await asyncio.sleep(10)
            finally:
                self.closed = True
        yield StreamFinished(
            Message.assistant("hello"),
            usage={"input_tokens": 1, "output_tokens": 1},
        )


async def _measured(
    body: bytes,
    *,
    limits: SSEParseLimits | None = None,
    deadline_at: float | None = None,
) -> list[SSEData]:
    response = FakeTransport(body).send("POST", "https://x", {}, b"", 1)
    with use_stream_controls(
        deadline_at=deadline_at,
        sse_limits=limits or SSEParseLimits(),
        retention=ContentRetentionPolicy(),
    ):
        return [item async for item in sse_data_events_measured(response)]


def test_sse_measured_events_report_first_byte_and_multiline_data() -> None:
    body = (
        b": heartbeat\n\n"
        b"data: first\n"
        b"data: second\n\n"
        b"data: [DONE]\n\n"
    )
    events = asyncio.run(_measured(body))
    data_events = [item for item in events if not item.first_byte_only]

    assert data_events[0].data == "first\nsecond"
    assert data_events[0].first_byte_at > 0
    assert events[-1].done is True
    assert data_events[0].event_lines == 3


def test_sse_event_and_buffer_limits_fail_closed() -> None:
    body = b"data: 1234567890\n\n"
    with pytest.raises(LLMStreamProtocolError, match="byte limit"):
        asyncio.run(_measured(
            body,
            limits=SSEParseLimits(max_event_bytes=4),
        ))
    with pytest.raises(LLMStreamProtocolError, match="buffered event"):
        asyncio.run(_measured(
            body,
            limits=SSEParseLimits(
                max_event_bytes=100,
                max_buffer_bytes=4,
            ),
        ))

    with pytest.raises(LLMStreamProtocolError, match="line limit"):
        asyncio.run(_measured(
            b"data: a\ndata: b\n\n",
            limits=SSEParseLimits(max_event_lines=1),
        ))
    assert classify_llm_error(
        LLMStreamProtocolError("SSE limit exceeded")).kind.value == (
            "protocol_error")


def test_sse_uses_shared_absolute_deadline() -> None:
    with pytest.raises(StreamDeadlineExceeded):
        asyncio.run(_measured(
            b"data: value\n\n",
            deadline_at=time.time() - 1,
        ))


def test_gateway_records_five_distinct_timestamps_and_retention() -> None:
    body = sse(
        {"choices": [{"delta": {"content": "hello"}}]},
        {
            "choices": [{"delta": {}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 2,
                "completion_tokens": 1,
                "total_tokens": 3,
            },
        },
    )
    provider = OpenAIProvider(
        model="m",
        api_key="key",
        transport=FakeTransport(
            body,
            headers={"x-request-id": "provider-request-1"},
        ),
    )
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"openai": provider},
        metrics=metrics,
    )

    async def run() -> None:
        async for _event in gateway.stream(
            [Message.user("hi")],
            context=GatewayContext(request_id="timing-request"),
        ):
            pass

    asyncio.run(run())
    attempt = metrics.attempts[0]
    assert attempt.request_started_at > 0
    assert (
        attempt.request_started_at
        <= attempt.response_headers_at
        <= attempt.first_byte_at
        <= attempt.first_generation_at
        <= attempt.normal_finished_at
    )
    assert attempt.first_byte_at >= attempt.response_headers_at
    assert attempt.provider_request_id == "provider-request-1"
    assert attempt.upstream_http_status == 200
    assert attempt.termination == StreamTermination.SSE_DONE.value
    assert attempt.retention_mode == "full"
    assert attempt.content_bytes_seen == len("hello")
    assert attempt.peak_buffer_bytes > 0


def test_openai_usage_stream_option_is_capability_gated() -> None:
    injected = OpenAIProvider(model="m", api_key="key")
    body = json.loads(
        injected.build_request(
            [Message.user("hi")], None)["body"])
    assert body["stream_options"] == {"include_usage": True}

    unsupported = OpenAIProvider(
        model="m",
        api_key="key",
        stream_usage=False,
    )
    body = json.loads(
        unsupported.build_request(
            [Message.user("hi")], None)["body"])
    assert "stream_options" not in body

    compatible = OpenAIProvider(
        model="m",
        api_key="key",
        base_url="https://compatible.example/v1",
    )
    body = json.loads(
        compatible.build_request(
            [Message.user("hi")], None)["body"])
    assert "stream_options" not in body

    opted_in = OpenAIProvider(
        model="m",
        api_key="key",
        base_url="https://compatible.example/v1",
        stream_usage=True,
    )
    body = json.loads(
        opted_in.build_request(
            [Message.user("hi")], None)["body"])
    assert body["stream_options"] == {"include_usage": True}


@pytest.mark.parametrize(
    "stream",
    [
        lambda: OpenAIProvider(
            model="m",
            api_key="key",
            transport=FakeTransport(sse(
                {"choices": [{"delta": {"content": "partial"}}]},
                done=False,
            )),
        ).stream([Message.user("hi")]),
        lambda: AnthropicProvider(
            model="m",
            api_key="key",
            transport=FakeTransport(sse(
                {"type": "message_start", "message": {}},
                done=False,
            )),
        ).stream([Message.user("hi")]),
        lambda: GeminiProvider(
            model="m",
            api_key="key",
            transport=FakeTransport(sse(
                {"candidates": [{"content": {"parts": [{"text": "x"}]}}]},
                done=False,
            )),
        ).stream([Message.user("hi")]),
    ],
)
def test_transport_eof_without_terminal_event_is_truncated(stream) -> None:
    async def run() -> None:
        async for _event in stream():
            pass

    with pytest.raises(LLMStreamTruncatedError):
        asyncio.run(run())


def test_client_cancellation_keeps_usage_unknown_and_execution_uncertain() -> None:
    provider = StreamProvider(cancel_after_text=True)
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"stream": provider},
        metrics=metrics,
        quota=InMemoryGatewayQuota(),
    )

    async def run() -> None:
        stream = gateway.stream(
            [Message.user("hi")],
            context=GatewayContext(request_id="cancel-request"),
        )
        first = await anext(stream)
        assert isinstance(first, TextDelta)
        await stream.aclose()

    asyncio.run(run())
    attempt = metrics.attempts[0]
    assert attempt.termination == StreamTermination.CANCELLED.value
    assert attempt.usage_source == "estimated"
    assert attempt.committed is True
    assert attempt.execution_uncertain is True
    assert attempt.settlement_status == "unknown_hold"
    assert metrics.records[0].input_tokens > 0


def test_gateway_marks_truncated_stream_and_does_not_fallback() -> None:
    primary = OpenAIProvider(
        model="m",
        api_key="key",
        transport=FakeTransport(sse(
            {"choices": [{"delta": {"content": "partial"}}]},
            done=False,
        )),
    )
    fallback = OpenAIProvider(
        model="fallback",
        api_key="key",
        transport=FakeTransport(sse(
            {"choices": [{"delta": {"content": "wrong"}}]},
        )),
    )
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"primary": primary, "fallback": fallback},
        default_provider="primary",
        fallback_providers=("fallback",),
        metrics=metrics,
    )

    with pytest.raises(LLMStreamTruncatedError):
        asyncio.run(_drain_gateway(gateway))

    attempt = metrics.attempts[0]
    assert attempt.committed is True
    assert attempt.termination == (
        StreamTermination.TRANSPORT_EOF_WITHOUT_TERMINAL.value)
    assert len(metrics.attempts) == 1


async def _drain_gateway(gateway: LLMGateway) -> None:
    async for _event in gateway.stream(
        [Message.user("hi")],
        context=GatewayContext(request_id="truncated-request"),
    ):
        pass


def test_retention_modes_bound_content_and_audit_buffers() -> None:
    metering = ContentAccumulator(ContentRetentionPolicy(
        mode=ContentRetentionMode.METERING,
    ))
    metering.add_text("hello")
    assert metering.content() is None
    assert metering.stats().content_bytes_seen == 5
    assert metering.stats().retained_content_bytes == 0

    full = ContentAccumulator(ContentRetentionPolicy(
        mode=ContentRetentionMode.FULL,
        max_content_bytes=3,
    ))
    full.add_text("hello")
    assert full.content() == "hel"
    assert full.stats().content_truncated is True

    audit = ContentAccumulator(ContentRetentionPolicy(
        mode=ContentRetentionMode.AUDIT,
        max_audit_bytes=5,
    ))
    audit.add_audit("123456789")
    assert audit.stats().audit_bytes_seen == 9
    assert audit.stats().retained_audit_bytes == 5
    assert audit.stats().audit_truncated is True


def test_audit_retention_exposes_limited_raw_events() -> None:
    body = sse({"choices": [{"delta": {"content": "x"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
    provider = OpenAIProvider(
        model="m",
        api_key="key",
        transport=FakeTransport(body),
    )

    async def run() -> StreamFinished:
        with use_stream_controls(
            deadline_at=time.time() + 30,
            sse_limits=SSEParseLimits(),
            retention=ContentRetentionPolicy(
                mode=ContentRetentionMode.AUDIT,
                max_audit_bytes=10_000,
            ),
        ):
            events = [
                event async for event in provider.stream([Message.user("hi")])
            ]
        finished = events[-1]
        assert isinstance(finished, StreamFinished)
        return finished

    finished = asyncio.run(run())
    assert finished.retention.mode == "audit"
    assert finished.retention.retained_audit_bytes > 0
    assert finished.message.provider_meta is not None
    assert finished.message.provider_meta["stream_audit_events"]
