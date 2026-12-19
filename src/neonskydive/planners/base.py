"""Planner contract.

A planner proposes *actions only*. Scope (allowed origins, limits, permissions,
budgets) always comes from the operator's task file, never from the model.
Model output is untrusted: it is parsed strictly, validated by the plan schema
and checked by the static policy before it is written for human review.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..plans import Budgets, Permissions, Plan, RetryPolicy

ACTION_TYPES = ["navigate", "fill", "click", "read_text", "assert_text"]

# JSON schema given to providers that support structured output. Flat, all fields
# required (nullable), no free-form objects: easy for small local models too.
PLANNER_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "action_id": {"type": "string"},
                    "type": {"type": "string", "enum": ACTION_TYPES},
                    "target": {"type": ["string", "null"]},
                    "url": {"type": ["string", "null"]},
                    "value": {"type": ["string", "null"]},
                    "contains": {"type": ["string", "null"]},
                },
                "required": ["action_id", "type", "target", "url", "value", "contains"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["actions"],
    "additionalProperties": False,
}


class PlannerError(Exception):
    pass


class BudgetExceeded(PlannerError):
    pass


class ScopeViolation(PlannerError):
    """The model tried to set operator-owned scope. Never repaired by re-asking."""


SCOPE_KEYS = {"allowed_origins", "allowed_paths", "permissions", "budgets", "max_steps", "timeout_s", "retry",
              "approvals", "approve", "task_id"}


class Task(BaseModel):
    """Operator-authored task: the goal plus the hard scope the plan must live in."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    goal: str = Field(max_length=2000)
    start_url: str
    allowed_origins: list[str] = Field(min_length=1)
    max_steps: int = 20
    timeout_s: float = 60.0
    retry: RetryPolicy = Field(default_factory=RetryPolicy)
    budgets: Budgets = Field(default_factory=Budgets)
    permissions: Permissions = Field(default_factory=Permissions)


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass
class Completion:
    text: str
    input_tokens: int
    output_tokens: int
    model: str = ""
    stop_reason: str = ""


@dataclass
class UsageMeter:
    """Enforces model call/token budgets. Checked before and after every call."""

    max_calls: int
    max_tokens: int
    usage: Usage = field(default_factory=Usage)

    def remaining_tokens(self) -> int:
        return max(0, self.max_tokens - self.usage.total_tokens)

    def before_call(self) -> None:
        if self.usage.calls >= self.max_calls:
            raise BudgetExceeded(f"model call budget ({self.max_calls}) exhausted")
        if self.remaining_tokens() <= 0:
            raise BudgetExceeded(f"model token budget ({self.max_tokens}) exhausted")

    def after_call(self, c: Completion) -> None:
        self.usage.calls += 1
        self.usage.input_tokens += max(0, c.input_tokens)
        self.usage.output_tokens += max(0, c.output_tokens)
        if self.usage.total_tokens > self.max_tokens:
            raise BudgetExceeded(
                f"model token budget exceeded: {self.usage.total_tokens} > {self.max_tokens}; result discarded"
            )


class Provider(Protocol):
    name: str
    is_local: bool

    def complete(self, system: str, user: str, *, max_output_tokens: int) -> Completion: ...


_JSON_OBJ_RE = re.compile(r"\{.*\}", re.DOTALL)


def parse_actions(text: str) -> list[dict[str, Any]]:
    """Strictly parse planner output into plan action dicts.

    Only a top-level {"actions": [...]} object is accepted. Any other top-level
    key (e.g. a model trying to widen allowed_origins) rejects the whole output.
    """
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):] if "{" in text else text
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        m = _JSON_OBJ_RE.search(text)
        if not m:
            raise PlannerError("planner output contains no JSON object") from None
        try:
            data = json.loads(m.group(0))
        except json.JSONDecodeError as e:
            raise PlannerError(f"planner output is not valid JSON: {e}") from e
    if isinstance(data, dict) and SCOPE_KEYS & set(data):
        raise ScopeViolation(f"planner tried to set operator scope fields {sorted(SCOPE_KEYS & set(data))}; "
                             "output discarded")
    if not isinstance(data, dict) or set(data) != {"actions"} or not isinstance(data["actions"], list):
        keys = sorted(data) if isinstance(data, dict) else type(data).__name__
        raise PlannerError(f"planner output must be exactly {{\"actions\": [...]}}; got keys {keys}")
    actions = []
    for raw in data["actions"]:
        if not isinstance(raw, dict):
            raise PlannerError("each action must be an object")
        extra = set(raw) - {"action_id", "type", "target", "url", "value", "contains"}
        if extra & SCOPE_KEYS:
            raise ScopeViolation(f"planner tried to set {sorted(extra & SCOPE_KEYS)} on an action; output discarded")
        if extra:
            raise PlannerError(f"unexpected action fields from planner: {sorted(extra)}")
        a: dict[str, Any] = {"action_id": raw.get("action_id"), "type": raw.get("type"), "args": {}}
        if raw.get("target") is not None:
            a["target"] = raw["target"]
        if raw.get("url") is not None:
            a["args"]["url"] = raw["url"]
        if raw.get("value") is not None:
            a["args"]["value"] = raw["value"]
        if raw.get("contains") is not None:
            a["args"]["contains"] = raw["contains"]
        actions.append(a)
    return actions


def build_plan(task: Task, actions: list[dict[str, Any]]) -> Plan:
    """Combine operator scope with planner actions. Scope fields come only from the task."""
    try:
        return Plan.model_validate({
            "task_id": task.task_id,
            "allowed_origins": task.allowed_origins,
            "max_steps": task.max_steps,
            "timeout_s": task.timeout_s,
            "retry": task.retry.model_dump(),
            "budgets": task.budgets.model_dump(),
            "permissions": task.permissions.model_dump(),
            "actions": actions,
        })
    except ValidationError as e:
        raise PlannerError(f"planner actions failed plan validation:\n{e}") from e
