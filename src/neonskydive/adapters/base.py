"""Adapter contract. Adapters perform actions; they never decide policy."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from ..guard import ActionScope, GuardEvent


class AdapterError(Exception):
    """An action failed inside the adapter (element missing, timeout, ...)."""


class TargetNotFound(AdapterError):
    pass


class TargetChanged(AdapterError):
    """The element changed or was replaced between authorization and input. Nothing was dispatched."""


FINGERPRINT_FIELDS = ("tag", "input_type", "name", "element_id", "autocomplete", "label", "href", "form_action",
                      "form_method", "visible", "hints", "download")


def fingerprint_diff(a: "ElementInfo", b: "ElementInfo") -> list[str]:
    return [f for f in FINGERPRINT_FIELDS if getattr(a, f) != getattr(b, f)]


@dataclass(frozen=True)
class ElementInfo:
    """What the policy needs to know about a target *before* acting on it.

    URLs are absolute (resolved against the current page) so the policy checks
    the real destination, not what the plan claims.
    """

    tag: str
    input_type: str | None = None
    name: str | None = None
    element_id: str | None = None
    autocomplete: str | None = None
    label: str = ""  # visible text / aria-label / value, truncated
    href: str | None = None  # resolved link destination
    form_action: str | None = None  # resolved destination if this submits a form
    form_method: str | None = None
    visible: bool = True  # rendered, non-zero size, not hidden via CSS/aria-hidden
    hints: str = ""  # class, role, aria-*, title, data-* values (truncated), for policy only
    download: bool = False  # link carries a download attribute


class Adapter(Protocol):
    name: str

    def start(self, allowed_origins: list[str], action_timeout_s: float) -> None: ...

    def close(self) -> None: ...

    def set_action_timeout(self, seconds: float) -> None: ...

    def current_url(self) -> str: ...

    def describe(self, selector: str) -> ElementInfo:
        """Resolve the selector once, pin that element, and report what it is."""
        ...

    def navigate(self, url: str) -> None: ...

    def fill(self, selector: str, value: str, expected: ElementInfo | None = None) -> None:
        """Fill the pinned element; raise TargetChanged (before typing) if it no longer matches `expected`."""
        ...

    def click(self, selector: str, expected: ElementInfo | None = None) -> None:
        """Click the pinned element; raise TargetChanged (before input) if it no longer matches `expected`."""
        ...

    def read_text(self, selector: str) -> str: ...

    def set_scope(self, scope: ActionScope | None) -> None:
        """What the current action may cause on the network (None = idle: nothing)."""
        ...

    def guard_events(self) -> list[GuardEvent]:
        """Requests refused by the guard so far (blocked subresources and violations)."""
        ...

    def state_signature(self) -> str:
        """Opaque hash of observable page state (URL, text, form values). Values are never returned."""
        ...

    def blocked_requests(self) -> list[str]:
        """URLs the adapter refused (for evidence)."""
        ...
