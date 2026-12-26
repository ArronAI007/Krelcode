"""Best-effort native clipboard image reader for terminal paste."""

from __future__ import annotations

import base64
import os
import platform
import shutil
import subprocess
import tempfile
from pathlib import Path

from krelcode.core.messages import ImageRef
from krelcode.state.session.attachments import MAX_IMAGE_BYTES


def read_clipboard_image(
    *,
    max_image_bytes: int = MAX_IMAGE_BYTES,
) -> ImageRef | None:
    """Return an image currently held by the OS clipboard, if available."""
    system = platform.system().lower()
    try:
        if system == "darwin":
            data = _read_macos()
        elif system == "linux":
            data = _read_linux()
        elif system == "windows":
            data = _read_windows()
        else:
            data = None
    except (OSError, subprocess.SubprocessError, ValueError):
        data = None
    if not data or len(data) > max_image_bytes:
        return None
    media_type = _media_type(data)
    if media_type is None:
        return None
    source_path = _materialize(data, media_type)
    return ImageRef(
        media_type=media_type,
        data_b64=base64.b64encode(data).decode("ascii"),
        source_path=str(source_path),
    )


def _read_macos() -> bytes | None:
    executable = shutil.which("osascript")
    if executable is None:
        return None
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as handle:
        path = Path(handle.name)
    try:
        script = "\n".join((
            "set imageData to the clipboard as «class PNGf»",
            f'set outFile to open for access POSIX file "{path}" '
            "with write permission",
            "set eof outFile to 0",
            "write imageData to outFile",
            "close access outFile",
        ))
        completed = subprocess.run(
            [executable, "-e", script],
            capture_output=True,
            timeout=3.0,
            check=False,
        )
        if completed.returncode != 0:
            return None
        return path.read_bytes()
    finally:
        try:
            path.unlink()
        except OSError:
            pass


def _read_linux() -> bytes | None:
    commands = (
        ("wl-paste", "--type", "image/png"),
        ("wl-paste", "--type", "image/jpeg"),
        ("xclip", "-selection", "clipboard", "-t", "image/png", "-o"),
        ("xclip", "-selection", "clipboard", "-t", "image/jpeg", "-o"),
    )
    for command in commands:
        executable = shutil.which(command[0])
        if executable is None:
            continue
        completed = subprocess.run(
            [executable, *command[1:]],
            capture_output=True,
            timeout=3.0,
            check=False,
        )
        if completed.returncode == 0 and _media_type(completed.stdout):
            return completed.stdout
    return None


def _read_windows() -> bytes | None:
    executable = shutil.which("powershell.exe") or shutil.which("powershell")
    if executable is None:
        return None
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as handle:
        path = Path(handle.name)
    try:
        escaped = str(path).replace("'", "''")
        script = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            "Add-Type -AssemblyName System.Drawing;"
            "$img=[System.Windows.Forms.Clipboard]::GetImage();"
            "if ($img -ne $null) {"
            f"$img.Save('{escaped}',[System.Drawing.Imaging.ImageFormat]::Png)"
            "}"
        )
        completed = subprocess.run(
            [executable, "-NoProfile", "-Command", script],
            capture_output=True,
            timeout=5.0,
            check=False,
        )
        if completed.returncode != 0 or not path.is_file():
            return None
        return path.read_bytes() if path.stat().st_size else None
    finally:
        try:
            path.unlink()
        except OSError:
            pass


def _media_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data[:6] in {b"GIF87a", b"GIF89a"}:
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _materialize(data: bytes, media_type: str) -> Path:
    """Keep clipboard images addressable for session persistence/reload."""
    suffix = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/gif": ".gif",
        "image/webp": ".webp",
    }[media_type]
    fd, raw_path = tempfile.mkstemp(prefix="krelcode-clipboard-", suffix=suffix)
    path = Path(raw_path)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except Exception:
        try:
            path.unlink()
        except OSError:
            pass
        raise
    return path


__all__ = ["read_clipboard_image"]
