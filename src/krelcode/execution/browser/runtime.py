"""Stable browser runtime facade."""

from __future__ import annotations

from .backend import (
    ALL_CAPABILITIES,
    BrowserBackend,
    BrowserBackendError,
    BrowserElement,
    BrowserOptions,
    BrowserPage,
    BrowserSessionError,
    PlaywrightBrowserBackend,
    StaticBrowserBackend,
)
from .runtime_control import BrowserRuntime

__all__ = [
    "ALL_CAPABILITIES",
    "BrowserBackend",
    "BrowserBackendError",
    "BrowserElement",
    "BrowserOptions",
    "BrowserPage",
    "BrowserRuntime",
    "BrowserSessionError",
    "PlaywrightBrowserBackend",
    "StaticBrowserBackend",
]
