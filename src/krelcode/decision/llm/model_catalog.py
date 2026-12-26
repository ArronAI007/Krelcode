"""Best-effort provider model discovery over their native HTTP APIs."""

from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request
from typing import Tuple


_NON_CHAT_MARKERS = (
    "embedding", "whisper", "tts", "dall-e", "moderation",
    "image", "audio", "transcribe", "speech",
)


def _is_chat_model(name: str) -> bool:
    lower = name.lower()
    return not any(marker in lower for marker in _NON_CHAT_MARKERS)


def _debug_failure(provider: str, error: BaseException) -> None:
    path = os.environ.get("KRELCODE_UI_DEBUG")
    if not path:
        return
    status = getattr(error, "code", "")
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(
                f"{time.time():.3f} model_catalog provider={provider} "
                f"error={type(error).__name__} status={status}\n")
    except OSError:
        return


def _get_json(url: str, headers: dict[str, str], timeout: float) -> object:
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", errors="replace"))


def fetch_provider_models(
    provider: str,
    base_url: str,
    api_key: str | None,
    *,
    timeout: float = 2.0,
) -> Tuple[str, ...]:
    """Return model ids advertised by a provider; failures fail closed to ()."""
    if not api_key or not base_url:
        return ()
    base = base_url.rstrip("/")
    try:
        if provider == "openai":
            payload = _get_json(
                f"{base}/models",
                {"Authorization": f"Bearer {api_key}"},
                timeout,
            )
            rows = payload.get("data") if isinstance(payload, dict) else None
            key = "id"
        elif provider == "anthropic":
            payload = _get_json(
                f"{base}/v1/models",
                {
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                },
                timeout,
            )
            rows = payload.get("data") if isinstance(payload, dict) else None
            key = "id"
        elif provider == "gemini":
            query = urllib.parse.urlencode({"key": api_key})
            payload = _get_json(
                f"{base}/v1beta/models?{query}", {}, timeout)
            rows = payload.get("models") if isinstance(payload, dict) else None
            key = "name"
        else:
            return ()
    except (OSError, ValueError, TypeError, KeyError) as exc:
        _debug_failure(provider, exc)
        return ()
    if not isinstance(rows, list):
        return ()
    result: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        value = str(row.get(key, "") or "").strip()
        if not value:
            continue
        if value.startswith("models/"):
            value = value[len("models/"):]
        if _is_chat_model(value):
            result.append(value)
    return tuple(sorted(set(result)))


__all__ = ["fetch_provider_models"]
