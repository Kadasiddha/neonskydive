"""Redaction and evidence writing. Raw input values are never persisted."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

MAX_TEXT = 500

_SECRET_PATTERNS = [
    (re.compile(r"\b(sk|pk|rk)[-_][A-Za-z0-9_-]{16,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "[REDACTED_KEY]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+"), "[REDACTED_JWT]"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key)\s*[:=]\s*\S+"), r"\1=[REDACTED]"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[REDACTED_EMAIL]"),
    (re.compile(r"\b(?:\d[ -]?){13,19}\b"), "[REDACTED_NUMBER]"),
    (re.compile(r"\b[A-Fa-f0-9]{32,}\b"), "[REDACTED_HEX]"),
]


def redact_text(text: str, limit: int = MAX_TEXT) -> str:
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    if len(text) > limit:
        text = text[:limit] + f"...[truncated {len(text) - limit} chars]"
    return text


def redact_value(value: str) -> str:
    """Form input values are never stored, only their length."""
    return f"[REDACTED len={len(value)}]"


def redact_url(url: str) -> str:
    p = urlsplit(url)
    netloc = p.hostname or ""
    if p.port:
        netloc += f":{p.port}"
    query = urlencode([(k, "[REDACTED]") for k, _ in parse_qsl(p.query, keep_blank_values=True)])
    return urlunsplit((p.scheme, netloc, p.path, query, ""))


class EvidenceWriter:
    """Writes receipts.jsonl (append per step) and result.json in a run directory."""

    def __init__(self, out_dir: Path | None):
        self.out_dir = out_dir
        if out_dir is not None:
            out_dir.mkdir(parents=True, exist_ok=True)
            self._receipts = out_dir / "receipts.jsonl"

    def receipt(self, data: dict[str, Any]) -> None:
        if self.out_dir is None:
            return
        with self._receipts.open("a", encoding="utf-8") as f:
            f.write(json.dumps(data, sort_keys=True) + "\n")

    def result(self, data: dict[str, Any]) -> None:
        if self.out_dir is None:
            return
        (self.out_dir / "result.json").write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
