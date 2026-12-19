"""Authorization rules for desktop accessibility actions (deny by default).

Hard denials are structural (app allow-list, secure fields, hidden or disabled targets, unknown action),
not keyword-based. The multilingual label heuristic from the browser policy is reused only to *escalate*
to human approval, never to allow.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..adapters.base import ElementInfo
from ..policy import CREDENTIAL_RE, normalize_text, risky_signal
from .model import AXNode, fingerprint, fingerprint_diff

ACTIONS = frozenset({"press", "set_value", "focus", "read"})
_PRESSABLE = frozenset({"button", "link", "checkbox", "radio", "menu_item", "tab", "list_item", "combo_box"})
_SETTABLE = frozenset({"text_field", "combo_box"})


class DesktopTargetChanged(Exception):
    """The element changed between authorization and execution; nothing was dispatched."""


@dataclass(frozen=True)
class DesktopDecision:
    allowed: bool
    needs_approval: bool
    reason: str

    @classmethod
    def deny(cls, reason: str) -> DesktopDecision:
        return cls(False, False, reason)


class DesktopPolicy:
    def __init__(self, allowed_apps: list[str], approved: frozenset[str] = frozenset()):
        if not allowed_apps:
            raise ValueError("allowed_apps must name at least one application")
        self.allowed_apps = {a.casefold() for a in allowed_apps}
        self.approved = approved  # action ids a human approved

    def check(self, action: str, node: AXNode, *, action_id: str = "") -> DesktopDecision:
        if action not in ACTIONS:
            return DesktopDecision.deny(f"unknown action {action!r}")
        if node.app_id.casefold() not in self.allowed_apps:
            return DesktopDecision.deny(f"application {node.app_id!r} is not in the allow-list")
        if not node.visible:
            return DesktopDecision.deny("target is not visible")
        if action == "read":
            if node.secure:
                return DesktopDecision.deny("reading a secure field is never allowed")
            return DesktopDecision(True, False, "read-only")
        if not node.enabled:
            return DesktopDecision.deny("target is disabled")
        if node.secure or self._credential_like(node):
            return DesktopDecision.deny("secure or credential field: never automated")
        if action == "set_value" and (node.role not in _SETTABLE or not node.editable):
            return DesktopDecision.deny(f"set_value on non-editable {node.role}")
        if action == "press" and node.role not in _PRESSABLE:
            return DesktopDecision.deny(f"press on non-pressable {node.role}")
        if action == "press":
            risk = risky_signal(ElementInfo(tag=node.role, label=node.name, hints=node.description))
            if risk:
                if action_id and action_id in self.approved:
                    return DesktopDecision(True, False, f"approved by human ({risk})")
                return DesktopDecision(False, True, f"needs approval: {risk}")
        return DesktopDecision(True, False, "allowed")

    @staticmethod
    def _credential_like(node: AXNode) -> bool:
        if node.role not in _SETTABLE:
            return False
        return bool(CREDENTIAL_RE.search(normalize_text(f"{node.name} {node.description}")))

    @staticmethod
    def verify_unchanged(expected: dict[str, object], current: AXNode | None) -> None:
        """Re-check right before input; raise if the target vanished or differs from what was authorized."""
        if current is None:
            raise DesktopTargetChanged("target no longer present")
        diff = fingerprint_diff(expected, fingerprint(current))
        if diff:
            raise DesktopTargetChanged(f"target changed: {', '.join(diff)}")
