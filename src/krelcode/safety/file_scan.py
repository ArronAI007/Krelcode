"""Optional file scanner adapters for imported untrusted artifacts."""

from __future__ import annotations

import inspect
import time
from collections.abc import Awaitable, Callable, Mapping

from ..contracts.file_scan import (
    FileScanRequest,
    FileScanResult,
    FileScanStatus,
    FileScannerPort,
)


FileScanCallback = Callable[
    [FileScanRequest],
    FileScanResult | Mapping[str, object] | bool | Awaitable[
        FileScanResult | Mapping[str, object] | bool],
]


class CallbackFileScanner(FileScannerPort):
    """Adapt an enterprise antivirus/YARA/sandbox scanner callback."""

    def __init__(
        self,
        callback: FileScanCallback,
        *,
        scanner_name: str = "callback",
        fail_closed: bool = True,
    ) -> None:
        self.callback = callback
        self.scanner_name = str(scanner_name or "callback")
        self.fail_closed = bool(fail_closed)

    async def scan(self, request: FileScanRequest) -> FileScanResult:
        started = time.monotonic()
        try:
            value = self.callback(request)
            if inspect.isawaitable(value):
                value = await value
            result = self._normalize(value)
        except Exception as exc:
            result = FileScanResult(
                status=FileScanStatus.ERROR,
                scanner=self.scanner_name,
                reason=f"{type(exc).__name__}: {exc}",
                fail_closed=self.fail_closed,
            )
        return FileScanResult(
            status=result.status,
            scanner=result.scanner or self.scanner_name,
            signature=result.signature,
            reason=result.reason,
            fail_closed=result.fail_closed,
            duration_ms=max(
                result.duration_ms,
                (time.monotonic() - started) * 1000.0,
            ),
            scanned_at=result.scanned_at,
            evidence=result.evidence,
        )

    def _normalize(
        self,
        value: FileScanResult | Mapping[str, object] | bool,
    ) -> FileScanResult:
        if isinstance(value, FileScanResult):
            return value
        if isinstance(value, bool):
            return FileScanResult(
                status=(
                    FileScanStatus.CLEAN
                    if value else FileScanStatus.MALICIOUS),
                scanner=self.scanner_name,
                fail_closed=self.fail_closed,
            )
        raw_evidence = value.get("evidence")
        return FileScanResult(
            status=str(value.get("status") or FileScanStatus.ERROR.value),
            scanner=str(value.get("scanner") or self.scanner_name),
            signature=str(value.get("signature") or ""),
            reason=str(value.get("reason") or ""),
            fail_closed=bool(value.get("fail_closed", self.fail_closed)),
            duration_ms=float(str(value.get("duration_ms") or 0.0)),
            evidence=(
                dict(raw_evidence)
                if isinstance(raw_evidence, Mapping)
                else {}
            ),
        )


__all__ = ["CallbackFileScanner", "FileScanCallback"]
