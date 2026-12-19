"""Backend-neutral accessibility node model.

Roles are normalized to a small vocabulary so the same policy applies to macOS AX roles (AXButton,
AXSecureTextField...), UI Automation control types (Button, Edit + IsPassword) and AT-SPI roles
(push button, password text...). Mapping from native roles is the job of each future backend.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

ROLES = frozenset({
    "window", "button", "link", "text_field", "secure_text_field", "checkbox", "radio", "menu_item",
    "combo_box", "list", "list_item", "tab", "static_text", "group", "image", "other",
})

FINGERPRINT_FIELDS = ("role", "name", "value_kind", "app_id", "path", "enabled", "visible", "secure", "editable",
                      "description")


@dataclass
class AXNode:
    role: str
    name: str = ""
    value: str = ""  # never logged or fingerprinted verbatim
    description: str = ""
    app_id: str = ""  # macOS bundle id / Windows exe name / AT-SPI application name
    path: str = ""  # stable path from the window root, e.g. "window[0]/group[1]/button[2]"
    focused: bool = False
    enabled: bool = True
    visible: bool = True
    secure: bool = False  # password / secure text entry
    editable: bool = False
    children: list[AXNode] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.role not in ROLES:
            raise ValueError(f"unknown role {self.role!r}")
        if self.role == "secure_text_field":
            self.secure = True

    @property
    def value_kind(self) -> str:
        return "empty" if not self.value else "set"

    def walk(self):
        yield self
        for c in self.children:
            yield from c.walk()


def fingerprint(node: AXNode) -> dict[str, object]:
    """Identity of a target as authorized; values are reduced to empty/set so secrets never enter it."""
    return {f: getattr(node, f) for f in FINGERPRINT_FIELDS}


def fingerprint_diff(a: dict[str, object], b: dict[str, object]) -> list[str]:
    return [f for f in FINGERPRINT_FIELDS if a.get(f) != b.get(f)]


def digest(node: AXNode) -> str:
    raw = "\0".join(f"{k}={v}" for k, v in fingerprint(node).items())
    return hashlib.sha256(raw.encode()).hexdigest()[:16]
