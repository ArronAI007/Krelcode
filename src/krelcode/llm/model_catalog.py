"""Best-effort provider model discovery over their native HTTP APIs."""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from typing import Tuple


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
    except (OSError, ValueError, TypeError, KeyError):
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
        result.append(value)
    return tuple(sorted(set(result)))


__all__ = ["fetch_provider_models"]
