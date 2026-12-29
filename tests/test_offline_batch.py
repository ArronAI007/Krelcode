"""Provider-native offline batch lane: runner, persistence and adapters."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Optional, Sequence, cast

import pytest

from fakes import FakeTransport
from krelcode.contracts.gateway_reliability import (
    BatchItemOutcome,
    BatchItemStatus,
    BatchJobHandle,
    BatchJobState,
    BatchJobStatus,
    BatchRequestItem,
)
from krelcode.core.errors import ConfigError
from krelcode.core.messages import Message
from krelcode.decision.llm.base import ProviderCapabilities
from krelcode.decision.llm.cache import (
    JsonBatchJobStore,
    ResponseCache,
)
from krelcode.decision.llm.providers.anthropic import AnthropicProvider
from krelcode.decision.llm.providers.openai import OpenAIProvider
from krelcode.scheduling.bootstrap.composition.providers import (
    offline_batch_runner_of,
)
from krelcode.scheduling.gateway.llm import LLMGateway
from krelcode.scheduling.gateway.llm_recovery import (
    BatchJobError,
    BatchJobTimeout,
    InMemoryBatchJobStore,
    OfflineBatchRunner,
)


def _item(custom_id: str, text: str, **kwargs: object) -> BatchRequestItem:
    return BatchRequestItem(
        custom_id=custom_id,
        messages=(Message.user(text),),
        task_id=f"task-{custom_id}",
        metadata={"project": "p", "scheduling_class": "background"},
        **kwargs,
    )


class _FakeBatchProvider:
    name = "fake"
    model = "fake-model"
    capabilities = ProviderCapabilities()

    def __init__(
        self,
        *,
        remaining_polls: int = 1,
        outcomes: Optional[dict[str, BatchItemOutcome]] = None,
    ) -> None:
        self.remaining_polls = remaining_polls
        self.outcomes = dict(outcomes or {})
        self.submitted: list[tuple[str, ...]] = []
        self.poll_count = 0
        self.fetch_count = 0
        self._job_seq = 0

    async def submit_batch(
        self, items: Sequence[BatchRequestItem], *, timeout: float | None = None,
    ) -> BatchJobHandle:
        self._job_seq += 1
        self.submitted.append(tuple(item.custom_id for item in items))
        return BatchJobHandle(
            job_id=f"job-{self._job_seq}",
            provider=self.name,
            status=BatchJobStatus.IN_PROGRESS,
            item_ids=tuple(item.custom_id for item in items),
            model=self.model,
            submitted_at=10.0,
            metadata={"remote": True},
        )

    async def poll_batch(self, job_id: str) -> BatchJobHandle:
        self.poll_count += 1
        if self.remaining_polls > 0:
            self.remaining_polls -= 1
            return BatchJobHandle(
                job_id=job_id,
                provider=self.name,
                status=BatchJobStatus.IN_PROGRESS,
                model=self.model,
                submitted_at=10.0,
                metadata={"poll": self.poll_count},
            )
        return BatchJobHandle(
            job_id=job_id,
            provider=self.name,
            status=BatchJobStatus.COMPLETED,
            model=self.model,
            submitted_at=10.0,
            completed_at=20.0,
            metadata={"poll": self.poll_count},
        )

    async def fetch_batch_results(
        self, job_id: str, item_ids: Sequence[str] = (),
    ) -> Sequence[BatchItemOutcome]:
        self.fetch_count += 1
        return tuple(
            self.outcomes.get(custom_id) or BatchItemOutcome(
                custom_id=custom_id,
                status=BatchItemStatus.SUCCEEDED,
                content=f"answer:{custom_id}",
                usage={"input_tokens": 2, "output_tokens": 1},
            )
            for custom_id in item_ids
        )


def test_offline_batch_runner_dedups_caches_and_isolates_item_failure() -> None:
    async def scenario() -> None:
        clock = [0.0]

        async def fake_sleep(delay: float) -> None:
            clock[0] += delay

        provider = _FakeBatchProvider(
            remaining_polls=1,
            outcomes={
                "a1": BatchItemOutcome(
                    custom_id="a1",
                    status=BatchItemStatus.SUCCEEDED,
                    content="answer:a1",
                    usage={"input_tokens": 5, "output_tokens": 2},
                ),
                "b": BatchItemOutcome(
                    custom_id="b",
                    status=BatchItemStatus.FAILED,
                    error="provider rejected this item",
                ),
            },
        )
        cache = ResponseCache(clock=lambda: clock[0])
        runner = OfflineBatchRunner(
            {"fake": provider},
            store=InMemoryBatchJobStore(),
            cache=cache,
            clock=lambda: clock[0],
            sleep=fake_sleep,
        )
        items = [
            _item("a1", "same background prompt"),
            _item("a2", "same background prompt"),
            _item("b", "different prompt"),
        ]
        state = await runner.run(
            "fake", items, poll_interval=1.0, timeout=10.0)
        # Exact duplicates are submitted once; independent item failure does
        # not discard the sibling success.
        assert provider.submitted == [("a1", "b")]
        assert state.status is BatchJobStatus.PARTIAL
        assert state.succeeded_count == 2
        assert state.failed_count == 1
        assert [item.custom_id for item in state.items] == ["a1", "a2", "b"]
        assert state.items[0].content == "answer:a1"
        assert state.items[1].content == "answer:a1"
        assert state.items[1].metadata["duplicate_of"] == "a1"
        assert state.items[2].status is BatchItemStatus.FAILED
        assert "provider rejected" in state.items[2].error
        assert state.items[0].usage == {"input_tokens": 5, "output_tokens": 2}

        # Subsequent identical background request is served from cache.
        cached_state = await runner.run(
            "fake", [_item("a3", "same background prompt")],
            poll_interval=1.0, timeout=10.0)
        assert provider.submitted == [("a1", "b")]
        assert cached_state.status is BatchJobStatus.COMPLETED
        assert cached_state.items[0].content == "answer:a1"
        assert cached_state.items[0].metadata["cache_hit"] is True

    asyncio.run(scenario())


def test_offline_batch_runner_rejects_tools_duplicates_and_unsupported() -> None:
    async def scenario() -> None:
        provider = _FakeBatchProvider()
        runner = OfflineBatchRunner({"fake": provider})
        with pytest.raises(BatchJobError, match="tools"):
            await runner.run(
                "fake",
                [BatchRequestItem(
                    "a",
                    (Message.user("q"),),
                    tools=({"name": "grep"},),
                )],
            )
        with pytest.raises(BatchJobError, match="重复"):
            await runner.run(
                "fake",
                [_item("a", "q1"), _item("a", "q2")],
            )
        with pytest.raises(BatchJobError, match="未知"):
            await runner.run("missing", [_item("a", "q")])
        foreground = BatchRequestItem(
            custom_id="fg",
            messages=(Message.user("realtime"),),
            metadata={"scheduling_class": "interactive"},
        )
        with pytest.raises(BatchJobError, match="后台"):
            await runner.run("fake", [foreground])
        high_priority = BatchRequestItem(
            custom_id="hp",
            messages=(Message.user("urgent"),),
            metadata={"priority": "high"},
        )
        with pytest.raises(BatchJobError, match="后台"):
            await runner.run("fake", [high_priority])
        too_soon = BatchRequestItem(
            custom_id="soon",
            messages=(Message.user("deadline"),),
            deadline_at=time.time() + 1.0,
            metadata={"scheduling_class": "background"},
        )
        with pytest.raises(BatchJobError, match="deadline"):
            await runner.run("fake", [too_soon])
        low_priority = BatchRequestItem(
            custom_id="low",
            messages=(Message.user("low priority"),),
            metadata={"priority": "low"},
        )
        assert low_priority.is_background is True
        assert foreground.is_background is False
        plain_gateway = LLMGateway({"plain": provider})
        plain_runner = OfflineBatchRunner({"plain": plain_gateway})
        with pytest.raises(BatchJobError, match="不支持"):
            await plain_runner.run("plain", [_item("a", "q")])
        with pytest.raises(ConfigError):
            offline_batch_runner_of(cast(object, provider))

    asyncio.run(scenario())


def test_offline_batch_runner_timeout_is_visible() -> None:
    async def scenario() -> None:
        clock = [0.0]

        async def fake_sleep(delay: float) -> None:
            clock[0] += delay

        provider = _FakeBatchProvider(remaining_polls=100)
        runner = OfflineBatchRunner(
            {"fake": provider},
            clock=lambda: clock[0],
            sleep=fake_sleep,
        )
        state = await runner.submit("fake", [_item("a", "q")])
        with pytest.raises(BatchJobTimeout):
            await runner.wait(
                state.job_id, poll_interval=1.0, timeout=0.1)

    asyncio.run(scenario())


def test_json_batch_job_store_survives_runner_restart(tmp_path) -> None:
    async def scenario() -> None:
        path = tmp_path / "batch-jobs.json"
        store = JsonBatchJobStore(path)
        provider = _FakeBatchProvider(remaining_polls=1)
        runner = OfflineBatchRunner({"fake": provider}, store=store)
        state = await runner.submit("fake", [_item("a", "q")])
        assert state.job_id == "job-1"
        assert isinstance(store.load(state.job_id), BatchJobState)
        assert [job.job_id for job in store.list_pending()] == ["job-1"]

        restored_store = JsonBatchJobStore(path)
        provider2 = _FakeBatchProvider(remaining_polls=0)
        runner2 = OfflineBatchRunner(
            {"fake": provider2}, store=restored_store)
        completed = await runner2.poll(state.job_id)
        assert completed.status is BatchJobStatus.COMPLETED
        assert completed.items[0].content == "answer:a"
        assert restored_store.list_pending() == ()
        assert restored_store.load(state.job_id).items[0].content == "answer:a"

    asyncio.run(scenario())


def test_openai_native_batch_submit_poll_and_result_parsing() -> None:
    async def scenario() -> None:
        output = "\n".join([
            json.dumps({
                "id": "r1",
                "custom_id": "a",
                "response": {
                    "status_code": 200,
                    "body": {
                        "choices": [{
                            "message": {"content": "ok"},
                            "finish_reason": "stop",
                        }],
                        "usage": {
                            "prompt_tokens": 3,
                            "completion_tokens": 2,
                        },
                    },
                },
            }),
            json.dumps({
                "id": "r2",
                "custom_id": "b",
                "response": {
                    "status_code": 500,
                    "body": {"error": {"message": "boom"}},
                },
            }),
        ]) + "\n"
        transport = FakeTransport([
            json.dumps({"id": "file-1", "object": "file"}).encode(),
            json.dumps({
                "id": "batch-1",
                "status": "validating",
                "created_at": 100,
            }).encode(),
            json.dumps({
                "id": "batch-1",
                "status": "completed",
                "created_at": 100,
                "completed_at": 200,
                "output_file_id": "file-out",
                "error_file_id": "",
            }).encode(),
            output.encode(),
        ])
        provider = OpenAIProvider(
            model="gpt-batch",
            api_key="sk-test",
            base_url="https://api.example/v1",
            transport=transport,
        )
        handle = await provider.submit_batch([
            _item("a", "question a"),
            _item("b", "question b"),
        ])
        assert handle.job_id == "batch-1"
        assert handle.status is BatchJobStatus.SUBMITTED
        assert handle.metadata["input_file_id"] == "file-1"
        upload = transport.requests[0]
        assert upload.url.endswith("/files")
        assert b'name="purpose"' in (upload.body or b"")
        assert b'"custom_id":"a"' in (upload.body or b"")
        create = transport.requests[1]
        assert create.url.endswith("/batches")
        assert create.json["input_file_id"] == "file-1"
        assert create.json["endpoint"] == "/v1/chat/completions"

        outcomes = await provider.fetch_batch_results(
            "batch-1", ("a", "b"))
        assert [outcome.custom_id for outcome in outcomes] == ["a", "b"]
        assert outcomes[0].status is BatchItemStatus.SUCCEEDED
        assert outcomes[0].content == "ok"
        assert outcomes[0].usage["input_tokens"] == 3
        assert outcomes[0].usage["output_tokens"] == 2
        assert outcomes[1].status is BatchItemStatus.FAILED
        assert "boom" in outcomes[1].error
        assert transport.requests[3].url.endswith("/files/file-out/content")

    asyncio.run(scenario())


def test_anthropic_native_batch_submit_poll_and_result_parsing() -> None:
    async def scenario() -> None:
        results = "\n".join([
            json.dumps({
                "custom_id": "a",
                "result": {
                    "type": "succeeded",
                    "message": {
                        "id": "msg_1",
                        "content": [{"type": "text", "text": "ok"}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 4, "output_tokens": 2},
                    },
                },
            }),
            json.dumps({
                "custom_id": "b",
                "result": {
                    "type": "errored",
                    "error": {"message": "bad"},
                },
            }),
        ]) + "\n"
        results_url = "https://api.example/v1/messages/batches/msgbatch_1/results"
        transport = FakeTransport([
            json.dumps({
                "id": "msgbatch_1",
                "processing_status": "in_progress",
                "created_at": 100,
                "results_url": results_url,
            }).encode(),
            json.dumps({
                "id": "msgbatch_1",
                "processing_status": "ended",
                "created_at": 100,
                "ended_at": 200,
                "results_url": results_url,
            }).encode(),
            results.encode(),
        ])
        provider = AnthropicProvider(
            model="claude-batch",
            api_key="sk-ant",
            base_url="https://api.example",
            transport=transport,
        )
        handle = await provider.submit_batch([
            _item("a", "question a"),
            _item("b", "question b"),
        ])
        assert handle.job_id == "msgbatch_1"
        assert handle.status is BatchJobStatus.IN_PROGRESS
        submit = transport.requests[0]
        assert submit.url.endswith("/v1/messages/batches")
        requests = submit.json["requests"]
        assert [entry["custom_id"] for entry in requests] == ["a", "b"]
        assert requests[0]["params"]["model"] == "claude-batch"
        assert "stream" not in requests[0]["params"]

        outcomes = await provider.fetch_batch_results(
            "msgbatch_1", ("a", "b"))
        assert outcomes[0].status is BatchItemStatus.SUCCEEDED
        assert outcomes[0].content == "ok"
        assert outcomes[0].finish_reason == "stop"
        assert outcomes[0].usage["input_tokens"] == 4
        assert outcomes[1].status is BatchItemStatus.FAILED
        assert "bad" in outcomes[1].error
        assert transport.requests[2].url == results_url

    asyncio.run(scenario())


def test_gateway_helper_exposes_shared_offline_batch_runner(tmp_path) -> None:
    provider = _FakeBatchProvider()
    gateway = LLMGateway({"fake": provider})

    async def scenario() -> None:
        store = JsonBatchJobStore(tmp_path / "batch-jobs.json")
        runner = offline_batch_runner_of(gateway, store=store)
        assert isinstance(runner, OfflineBatchRunner)
        assert runner is offline_batch_runner_of(gateway)
        state = await runner.submit("fake", [_item("a", "q")])
        assert store.load(state.job_id) is not None

    asyncio.run(scenario())
