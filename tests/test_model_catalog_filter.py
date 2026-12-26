from __future__ import annotations

from krelcode.decision.llm import model_catalog


def test_remote_catalog_filters_non_chat_models(monkeypatch) -> None:
    monkeypatch.setattr(
        model_catalog,
        "_get_json",
        lambda *_args, **_kwargs: {
            "data": [
                {"id": "gpt-4o"},
                {"id": "text-embedding-3-large"},
                {"id": "whisper-1"},
            ],
        },
    )
    assert model_catalog.fetch_provider_models(
        "openai", "https://example.test", "key") == ("gpt-4o",)
