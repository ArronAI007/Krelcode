from __future__ import annotations

import urllib.request

from krelcode.decision.llm.model_catalog import fetch_provider_models


def test_model_catalog_failure_is_debug_logged(monkeypatch, tmp_path) -> None:
    log = tmp_path / "ui.log"
    monkeypatch.setenv("KRELCODE_UI_DEBUG", str(log))

    def fail(*_args, **_kwargs):
        raise OSError("network down")

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    assert fetch_provider_models("openai", "https://example.test", "key") == ()
    text = log.read_text(encoding="utf-8")
    assert "model_catalog provider=openai" in text
    assert "OSError" in text


def test_model_catalog_missing_key_does_not_log(monkeypatch, tmp_path) -> None:
    log = tmp_path / "ui.log"
    monkeypatch.setenv("KRELCODE_UI_DEBUG", str(log))
    assert fetch_provider_models("openai", "https://example.test", "") == ()
    assert not log.exists()
