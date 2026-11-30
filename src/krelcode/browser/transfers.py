"""Bounded browser file transfers for the Playwright backend."""

from __future__ import annotations

import hashlib
import mimetypes
import os
import re
import uuid
from pathlib import Path
from typing import Any

ELEMENT_ID_RE = re.compile(r"^e[1-9][0-9]{0,3}$")


class BrowserTransferError(RuntimeError):
    pass


async def download_page_file(
    page: Any,
    element_id: str,
    path: Path,
    *,
    max_bytes: int,
    timeout: float,
) -> dict[str, Any]:
    _validate_element_id(element_id)
    locator = page.locator(
        f'[data-krelcode-element-id="{element_id}"]')
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.parent / (
        f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.download")
    try:
        async with page.expect_download(
            timeout=max(1.0, timeout) * 1000
        ) as pending:
            await locator.click(timeout=max(1.0, timeout) * 1000)
        download = await pending.value
        await download.save_as(str(temp_path))
        size = temp_path.stat().st_size
        if size > max_bytes:
            raise BrowserTransferError(
                f"下载文件超过大小上限（{size} bytes，上限 {max_bytes}）")
        os.replace(temp_path, path)
        payload = path.read_bytes()
        return {
            "path": str(path),
            "bytes": size,
            "media_type": (
                mimetypes.guess_type(path.name)[0]
                or "application/octet-stream"
            ),
            "sha256": hashlib.sha256(payload).hexdigest(),
        }
    finally:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass


async def upload_page_file(
    page: Any,
    element_id: str,
    path: Path,
    *,
    timeout: float,
) -> dict[str, Any]:
    _validate_element_id(element_id)
    locator = page.locator(
        f'[data-krelcode-element-id="{element_id}"]')
    await locator.set_input_files(
        str(path),
        timeout=max(1.0, timeout) * 1000,
    )
    return {
        "path": str(path),
        "bytes": path.stat().st_size,
        "element_id": element_id,
        "media_type": (
            mimetypes.guess_type(path.name)[0]
            or "application/octet-stream"
        ),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def _validate_element_id(element_id: str) -> None:
    if not ELEMENT_ID_RE.fullmatch(str(element_id or "")):
        raise BrowserTransferError("element_id 非法")


__all__ = [
    "BrowserTransferError",
    "download_page_file",
    "upload_page_file",
]
