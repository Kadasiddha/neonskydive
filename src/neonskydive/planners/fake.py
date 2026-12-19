"""Deterministic scripted provider: model-independent tests and offline demos.

Script file format (JSON):
    {"responses": [{"text": "<raw model output>", "input_tokens": 100, "output_tokens": 50}, ...]}
Responses are returned in order; prompts are recorded for assertions.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .base import Completion, PlannerError


class ScriptedProvider:
    name = "fake"
    is_local = True

    def __init__(self, responses: list[dict[str, Any]]):
        self.responses = list(responses)
        self.prompts: list[tuple[str, str, int]] = []
        self.substitutions: dict[str, str] = {}  # ${NAME} -> value, applied to scripted text

    @classmethod
    def from_file(cls, path: str | Path) -> ScriptedProvider:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("responses"), list):
            raise PlannerError("script must be {\"responses\": [...]}")
        return cls(data["responses"])

    def complete(self, system: str, user: str, *, max_output_tokens: int) -> Completion:
        self.prompts.append((system, user, max_output_tokens))
        if not self.responses:
            raise PlannerError("scripted provider has no responses left")
        r = self.responses.pop(0)
        text = r["text"] if isinstance(r.get("text"), str) else json.dumps(r.get("json"))
        for key, value in self.substitutions.items():
            text = text.replace("${" + key + "}", value)
        return Completion(text=text, input_tokens=int(r.get("input_tokens", len(system + user) // 4)),
                          output_tokens=int(r.get("output_tokens", len(text) // 4)), model="scripted")
