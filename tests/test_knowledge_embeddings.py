"""Semantic embedding and hybrid Knowledge recall tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Sequence

from krelcode.contracts.knowledge_query import KnowledgeQuery
from krelcode.state.knowledge.embeddings import OpenAICompatibleEmbeddingModel
from krelcode.state.knowledge.local import LocalKnowledgeBase


class _ConceptEmbeddingModel:
    model_version = "concept-test-v1"

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def embed_texts(
        self,
        texts: Sequence[str],
    ) -> tuple[tuple[float, ...], ...]:
        self.calls.append(tuple(texts))
        output: list[tuple[float, ...]] = []
        for text in texts:
            lowered = text.lower()
            output.append((
                1.0 if any(term in lowered for term in (
                    "rollback", "revert", "restore")) else 0.0,
                1.0 if any(term in lowered for term in (
                    "authentication", "login", "token")) else 0.0,
                0.1,
            ))
        return tuple(output)


class _Response:
    status = 200

    def __init__(self, payload: dict[str, object]) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self, amount: int = -1) -> bytes:
        return self._body if amount < 0 else self._body[:amount]

    def close(self) -> None:
        return


class _Transport:
    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, str], bytes, float]] = []

    def post(
        self,
        url: str,
        *,
        headers: dict[str, str],
        body: bytes,
        timeout: float,
    ) -> _Response:
        self.requests.append((url, dict(headers), body, timeout))
        return _Response({
            "data": [
                {"index": 1, "embedding": [0.0, 3.0, 0.0]},
                {"index": 0, "embedding": [4.0, 0.0, 0.0]},
            ],
        })


def _write_doc(root: Path, text: str) -> None:
    directory = root / ".krelcode" / "knowledge"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "runbook.md").write_text(text, encoding="utf-8")
    (directory / "runbook.md.meta.json").write_text(
        json.dumps({"title": "Release recovery"}),
        encoding="utf-8",
    )


def test_semantic_candidate_is_recalled_without_lexical_overlap(
    tmp_path: Path,
) -> None:
    _write_doc(
        tmp_path,
        "# Release recovery\n\nRevert the deployment to the last known state.",
    )
    model = _ConceptEmbeddingModel()
    base = LocalKnowledgeBase(
        tmp_path,
        home=tmp_path / "home",
        embedding_model=model,
    )
    model.calls.clear()

    result = base.search(KnowledgeQuery(
        query="rollback",
        principal="local",
    ))

    assert len(result.hits) == 1
    assert result.hits[0].document.title == "Release recovery"
    assert result.hits[0].matched_terms == ()
    assert "semantic" in result.hits[0].retrieval_reason
    assert model.calls == [("rollback",)]


def test_unchanged_refresh_reuses_chunk_embeddings(tmp_path: Path) -> None:
    _write_doc(tmp_path, "# Release recovery\n\nRevert the deployment.")
    model = _ConceptEmbeddingModel()
    base = LocalKnowledgeBase(
        tmp_path,
        home=tmp_path / "home",
        embedding_model=model,
    )
    first_calls = list(model.calls)
    assert first_calls
    assert base.index_state().embedded_chunks == base.index_state().chunks
    model.calls.clear()

    base.refresh()

    assert model.calls == []
    assert base.index_state().embedded_chunks == base.index_state().chunks


def test_openai_compatible_embedding_model_orders_and_normalizes_vectors() -> None:
    transport = _Transport()
    model = OpenAICompatibleEmbeddingModel(
        model="embed-test",
        base_url="https://embedding.example/v1",
        api_key="secret",
        batch_size=2,
        transport=transport,
    )

    vectors = model.embed_texts(("first", "second"))

    assert vectors == ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0))
    assert len(transport.requests) == 1
    url, headers, body, timeout = transport.requests[0]
    assert url == "https://embedding.example/v1/embeddings"
    assert headers["Authorization"] == "Bearer secret"
    assert json.loads(body)["input"] == ["first", "second"]
    assert timeout == 30.0
