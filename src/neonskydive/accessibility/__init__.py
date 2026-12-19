"""Experimental, backend-neutral desktop accessibility layer (S3 investigation; not wired into the engine).

Nothing here asks the OS for permission, opens a permission prompt, or reads another application's UI.
`probe()` only reports whether a platform accessibility API *could* be used and what permission it would need.
The policy and the fake backend let the desktop authorization rules be tested deterministically
before any real adapter (macOS AX, Windows UI Automation, Linux AT-SPI2) exists.
"""

from __future__ import annotations

from .model import AXNode, fingerprint, fingerprint_diff
from .policy import DesktopDecision, DesktopPolicy, DesktopTargetChanged
from .probe import ProbeResult, probe
from .fake import FakeAccessibilityBackend, demo_tree

__all__ = [
    "AXNode", "fingerprint", "fingerprint_diff",
    "DesktopDecision", "DesktopPolicy", "DesktopTargetChanged",
    "ProbeResult", "probe",
    "FakeAccessibilityBackend", "demo_tree",
]
