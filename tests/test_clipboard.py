"""Native clipboard image bridge tests."""

from __future__ import annotations

import subprocess
from pathlib import Path

from krelcode.interfaces.ui import clipboard


def test_linux_wayland_clipboard_png_is_detected(monkeypatch):
    payload = b"\x89PNG\r\n\x1a\nclipboard"
    monkeypatch.setattr(clipboard.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        clipboard.shutil,
        "which",
        lambda name: "/usr/bin/wl-paste" if name == "wl-paste" else None,
    )
    monkeypatch.setattr(
        clipboard.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, stdout=payload, stderr=b""),
    )

    try:
        image = clipboard.read_clipboard_image()

        assert image is not None
        assert image.media_type == "image/png"
        assert image.data_b64
        assert image.source_path is not None
        assert Path(image.source_path).read_bytes() == payload
    finally:
        if image is not None and image.source_path is not None:
            Path(image.source_path).unlink(missing_ok=True)


def test_unknown_clipboard_payload_is_ignored(monkeypatch):
    monkeypatch.setattr(clipboard.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        clipboard.shutil,
        "which",
        lambda name: "/usr/bin/wl-paste" if name == "wl-paste" else None,
    )
    monkeypatch.setattr(
        clipboard.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, stdout=b"not an image", stderr=b""),
    )

    assert clipboard.read_clipboard_image() is None


def test_oversized_clipboard_image_is_ignored(monkeypatch):
    payload = b"\x89PNG\r\n\x1a\n" + b"x" * 100
    monkeypatch.setattr(clipboard.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        clipboard.shutil,
        "which",
        lambda name: "/usr/bin/wl-paste" if name == "wl-paste" else None,
    )
    monkeypatch.setattr(
        clipboard.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, stdout=payload, stderr=b""),
    )

    assert clipboard.read_clipboard_image(max_image_bytes=20) is None
