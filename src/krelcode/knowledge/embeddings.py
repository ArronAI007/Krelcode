"""Optional OpenAI-compatible semantic embedding adapter.

The Knowledge index remains dependency-free. Embeddings are opt-in and use the
standard ``POST /embeddings`` protocol, with transport injection for offline
tests.
"""

from __future__ import annotations

import json
import math
import os
import urllib.error
import urllib.request
from typing import Mapping, Protocol, Sequence, cast

from krelcode.contracts.knowledge_index import SemanticEmbeddingPort

DEFAULT_EMBEDDING_TIMEOUT = 30.0
DEFAULT_EMBEDDING_BATCH_SIZE = 64
MAX_EMBEDDING_RESPONSE_BYTES = 32 * 1024 * 1024


class EmbeddingError(RuntimeError):
    """Raised when an embedding request or response is invalid."""


class EmbeddingTransportResponse(Protocol):
    status: int

    def read(self, amount: int = -1) -> bytes: ...

    def close(self) -> None: ...


class EmbeddingTransport(Protocol):
    def post(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes,
        timeout: float,
    ) -> EmbeddingTransportResponse: ...


class UrllibEmbeddingTransport:
    def post(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes,
        timeout: float,
    ) -> EmbeddingTransportResponse:
        request = urllib.request.Request(
            url,
            data=body,
            headers=dict(headers),
            method="POST",
        )
        try:
            response = urllib.request.urlopen(request, timeout=timeout)
            return cast(EmbeddingTransportResponse, response)
        except urllib.error.HTTPError as exc:
            return _HTTPErrorResponse(exc)
        except urllib.error.URLError as exc:
            raise EmbeddingError(
                f"embedding network error: {exc.reason}") from exc
        except TimeoutError as exc:
            raise EmbeddingError("embedding request timed out") from exc


class OpenAICompatibleEmbeddingModel(SemanticEmbeddingPort):
    def __init__(
        self,
        *,
        model: str,
        base_url: str = "https://api.openai.com/v1",
        api_key: str = "",
        timeout: float = DEFAULT_EMBEDDING_TIMEOUT,
        batch_size: int = DEFAULT_EMBEDDING_BATCH_SIZE,
        dimensions: int | None = None,
        transport: EmbeddingTransport | None = None,
    ) -> None:
        resolved_model = str(model or "").strip()
        if not resolved_model:
            raise ValueError("embedding model 不能为空")
        self.model = resolved_model
        self.base_url = str(base_url or "").rstrip("/")
        if not self.base_url:
            raise ValueError("embedding base_url 不能为空")
        self.api_key = str(api_key or "")
        self.timeout = max(0.1, float(timeout))
        self.batch_size = max(1, min(int(batch_size), 256))
        self.dimensions = (
            max(1, int(dimensions))
            if dimensions is not None else None
        )
        self.transport = transport or UrllibEmbeddingTransport()

    @property
    def model_version(self) -> str:
        suffix = f":{self.dimensions}" if self.dimensions else ""
        return f"openai-compatible:{self.model}{suffix}"

    def embed_texts(
        self,
        texts: Sequence[str],
    ) -> tuple[tuple[float, ...], ...]:
        values = tuple(str(text or "").strip() for text in texts)
        if not values:
            return ()
        output: list[tuple[float, ...]] = []
        expected_dimension: int | None = None
        for offset in range(0, len(values), self.batch_size):
            batch = values[offset:offset + self.batch_size]
            vectors = self._embed_batch(batch)
            for vector in vectors:
                if expected_dimension is None:
                    expected_dimension = len(vector)
                if not vector or len(vector) != expected_dimension:
                    raise EmbeddingError(
                        "embedding response dimensions are inconsistent")
                output.append(vector)
        return tuple(output)

    def _embed_batch(
        self,
        texts: Sequence[str],
    ) -> tuple[tuple[float, ...], ...]:
        if not self.api_key:
            raise EmbeddingError("embedding API key 未配置")
        payload: dict[str, object] = {
            "model": self.model,
            "input": list(texts),
        }
        if self.dimensions is not None:
            payload["dimensions"] = self.dimensions
        body = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        response = self.transport.post(
            f"{self.base_url}/embeddings",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            body=body,
            timeout=self.timeout,
        )
        try:
            raw = response.read(MAX_EMBEDDING_RESPONSE_BYTES + 1)
        finally:
            response.close()
        if response.status < 200 or response.status >= 300:
            detail = raw[:500].decode("utf-8", errors="replace")
            raise EmbeddingError(
                f"embedding HTTP {response.status}: {detail}")
        if len(raw) > MAX_EMBEDDING_RESPONSE_BYTES:
            raise EmbeddingError("embedding response exceeds size budget")
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EmbeddingError("embedding response is not valid JSON") from exc
        data = decoded.get("data") if isinstance(decoded, Mapping) else None
        if not isinstance(data, list) or len(data) != len(texts):
            raise EmbeddingError("embedding response count mismatch")
        indexed: dict[int, tuple[float, ...]] = {}
        for position, item in enumerate(data):
            if not isinstance(item, Mapping):
                raise EmbeddingError("embedding response item is not an object")
            index = item.get("index", position)
            embedding = item.get("embedding")
            if (
                not isinstance(index, int)
                or index < 0
                or index >= len(texts)
                or not isinstance(embedding, list)
            ):
                raise EmbeddingError("embedding response item is invalid")
            try:
                vector = tuple(float(value) for value in embedding)
            except (TypeError, ValueError) as exc:
                raise EmbeddingError(
                    "embedding response contains non-numeric values") from exc
            if not vector or not all(math.isfinite(value) for value in vector):
                raise EmbeddingError(
                    "embedding response contains invalid numbers")
            indexed[index] = _normalize(vector)
        if set(indexed) != set(range(len(texts))):
            raise EmbeddingError("embedding response indices are incomplete")
        return tuple(indexed[index] for index in range(len(texts)))


def openai_embedding_from_config(
    config: Mapping[str, object],
    *,
    environ: Mapping[str, str] | None = None,
) -> OpenAICompatibleEmbeddingModel | None:
    env = os.environ if environ is None else environ
    model = str(
        config.get("embedding_model")
        or env.get("KRELCODE_KNOWLEDGE_EMBEDDING_MODEL")
        or ""
    ).strip()
    if not model:
        return None
    base_url = str(
        config.get("embedding_base_url")
        or env.get("KRELCODE_KNOWLEDGE_EMBEDDING_BASE_URL")
        or env.get("OPENAI_BASE_URL")
        or "https://api.openai.com/v1"
    )
    key_env = str(
        config.get("embedding_api_key_env")
        or "OPENAI_API_KEY"
    ).strip()
    api_key = env.get(key_env, "") if key_env else ""
    dimensions = _optional_int(config.get("embedding_dimensions"))
    return OpenAICompatibleEmbeddingModel(
        model=model,
        base_url=base_url,
        api_key=api_key,
        timeout=_bounded_float(
            config.get("embedding_timeout"),
            DEFAULT_EMBEDDING_TIMEOUT,
        ),
        batch_size=_bounded_int(
            config.get("embedding_batch_size"),
            DEFAULT_EMBEDDING_BATCH_SIZE,
        ),
        dimensions=dimensions,
    )


class _HTTPErrorResponse:
    def __init__(self, error: urllib.error.HTTPError) -> None:
        self.status = int(error.code)
        self._error = error

    def read(self, amount: int = -1) -> bytes:
        return self._error.read(amount)

    def close(self) -> None:
        self._error.close()


def _optional_int(value: object) -> int | None:
    if value in (None, "", 0, "0"):
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError) as exc:
        raise ValueError("embedding integer config is invalid") from exc


def _bounded_int(value: object, default: int) -> int:
    if value in (None, ""):
        return default
    try:
        return int(str(value))
    except (TypeError, ValueError) as exc:
        raise ValueError("embedding integer config is invalid") from exc


def _bounded_float(value: object, default: float) -> float:
    if value in (None, ""):
        return default
    try:
        return float(str(value))
    except (TypeError, ValueError) as exc:
        raise ValueError("embedding float config is invalid") from exc


def _normalize(vector: tuple[float, ...]) -> tuple[float, ...]:
    norm = math.sqrt(sum(value * value for value in vector))
    if norm <= 0:
        raise EmbeddingError("embedding vector has zero norm")
    return tuple(value / norm for value in vector)


__all__ = [
    "EmbeddingError",
    "EmbeddingTransport",
    "EmbeddingTransportResponse",
    "OpenAICompatibleEmbeddingModel",
    "UrllibEmbeddingTransport",
    "openai_embedding_from_config",
]
