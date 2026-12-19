"""Adapter registry. Unknown adapter names fail clearly."""

from __future__ import annotations

from .base import Adapter, AdapterError, ElementInfo, TargetNotFound

__all__ = ["Adapter", "AdapterError", "ElementInfo", "TargetNotFound", "create_adapter", "ADAPTERS"]

ADAPTERS = ("playwright", "fake")


def create_adapter(name: str, *, origin: str | None = None, headless: bool = True) -> Adapter:
    if name == "playwright":
        from .playwright_adapter import PlaywrightAdapter

        return PlaywrightAdapter(headless=headless)
    if name == "fake":
        from .fake import FakeAdapter, fixture_like_site

        o = origin or "http://127.0.0.1:8000"
        return FakeAdapter(o, fixture_like_site(o))
    raise AdapterError(f"unknown adapter {name!r}; available: {', '.join(ADAPTERS)}")
