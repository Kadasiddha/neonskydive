"""Read-only, prompt-free capability probe for platform accessibility APIs.

macOS: calls AXIsProcessTrusted() only. AXIsProcessTrustedWithOptions(kAXTrustedCheckOptionPrompt) is never used,
so no System Settings prompt appears. Windows: checks that UIAutomationCore.dll can be found and whether comtypes
is importable (no COM object is created). Linux: checks for the AT-SPI GObject bindings and a D-Bus session
address (no bus connection is opened).
"""

from __future__ import annotations

import ctypes
import ctypes.util
import importlib.util
import os
import platform
import sys
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class ProbeResult:
    platform: str
    api: str
    status: str  # available | unavailable | unknown
    reason: str
    permission: str  # what a user would have to grant for a real adapter

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def probe() -> ProbeResult:
    try:
        if sys.platform == "darwin":
            return _macos()
        if sys.platform.startswith("win"):
            return _windows()
        if sys.platform.startswith("linux"):
            return _linux()
    except Exception as e:  # a probe must never crash doctor
        return ProbeResult(sys.platform, "?", "unknown", f"probe error: {type(e).__name__}", "n/a")
    return ProbeResult(sys.platform, "none", "unavailable", "no supported accessibility API on this OS", "n/a")


_MAC_PERMISSION = ("macOS Accessibility (TCC): System Settings > Privacy & Security > Accessibility, "
                   "enable the host app (Terminal/IDE/Python). Granted by the user; never requested by NeonSkydive.")


def _macos() -> ProbeResult:
    path = "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
    try:
        lib = ctypes.cdll.LoadLibrary(path)
    except OSError as e:
        return ProbeResult("darwin", "AX API", "unavailable", f"ApplicationServices not loadable: {e}",
                           _MAC_PERMISSION)
    fn = lib.AXIsProcessTrusted
    fn.restype = ctypes.c_bool
    fn.argtypes = []
    trusted = bool(fn())
    if trusted:
        return ProbeResult("darwin", "AX API", "available", "AXIsProcessTrusted() = true for this process tree",
                           _MAC_PERMISSION)
    return ProbeResult("darwin", "AX API", "unavailable",
                       "AXIsProcessTrusted() = false (no Accessibility permission; not requested)", _MAC_PERMISSION)


def _windows() -> ProbeResult:
    perm = ("None for same-integrity apps in an interactive desktop session; UIAccess/elevation needed to "
            "drive elevated windows (not supported).")
    found = ctypes.util.find_library("UIAutomationCore")
    has_comtypes = importlib.util.find_spec("comtypes") is not None
    if not found:
        return ProbeResult("win32", "UI Automation", "unavailable", "UIAutomationCore.dll not found", perm)
    if not has_comtypes:
        return ProbeResult("win32", "UI Automation", "unknown",
                           "UIAutomationCore.dll present; optional 'comtypes' binding not installed", perm)
    return ProbeResult("win32", "UI Automation", "available", "UIAutomationCore.dll and comtypes present", perm)


def _linux() -> ProbeResult:
    perm = ("No OS permission prompt; requires a desktop session with at-spi2-core running and "
            "toolkit accessibility enabled (e.g. GTK_MODULES / org.gnome.desktop.interface toolkit-accessibility).")
    has_gi = importlib.util.find_spec("gi") is not None
    bus = bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS"))
    display = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    if not has_gi:
        return ProbeResult("linux", "AT-SPI2", "unavailable", "PyGObject ('gi') not installed", perm)
    if not (bus and display):
        return ProbeResult("linux", "AT-SPI2", "unavailable",
                           f"no desktop session (dbus={'yes' if bus else 'no'}, display={'yes' if display else 'no'})",
                           perm)
    return ProbeResult("linux", "AT-SPI2", "unknown",
                       "gi + session bus present; Atspi typelib not loaded by the probe (import has side effects)",
                       perm)


def host_summary() -> dict[str, str]:
    return {"python": platform.python_version(), "platform": sys.platform, "machine": platform.machine(),
            "os": f"{platform.system()} {platform.release()}"}
