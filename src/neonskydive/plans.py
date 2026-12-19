"""Typed plan schema.

A plan is untrusted input (it may come from a model). The schema only checks
shape; the policy module decides what is actually allowed. Any risk level the
plan declares is recorded but never trusted.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

# The closed set of actions S1 understands. Anything else fails validation.
ActionType = Literal["navigate", "fill", "click", "read_text", "assert_text"]
KNOWN_ACTIONS: frozenset[str] = frozenset(ActionType.__args__)  # type: ignore[attr-defined]

HARD_MAX_STEPS = 200
HARD_MAX_TIMEOUT_S = 600.0

_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class Postcondition(BaseModel):
    """Optional check that runs after an action succeeds."""

    model_config = ConfigDict(extra="forbid")

    url_path: str | None = None
    text_contains: str | None = Field(default=None, max_length=500)
    target: str | None = Field(default=None, max_length=300)


class RetryPolicy(BaseModel):
    """Bounded retry. Only applied where a retry cannot repeat a side effect."""

    model_config = ConfigDict(extra="forbid")

    max_attempts: int = Field(default=2, ge=1, le=5)
    backoff_s: float = Field(default=0.25, ge=0, le=10)


class Budgets(BaseModel):
    """Hard ceilings. None means "no extra ceiling beyond the built-in limits"."""

    model_config = ConfigDict(extra="forbid")

    max_attempts_total: int | None = Field(default=None, ge=1, le=1000)
    max_model_tokens: int | None = Field(default=None, ge=1, le=2_000_000)
    max_model_calls: int | None = Field(default=None, ge=1, le=100)
    max_memory_mb: int | None = Field(default=None, ge=64, le=65_536)


class Permissions(BaseModel):
    """Operator-scoped grants. Everything not granted here is denied."""

    model_config = ConfigDict(extra="forbid")

    # Same-origin form actions (exact paths) that may be submitted, e.g. ["/submit"].
    submit_forms: list[str] = Field(default_factory=list, max_length=50)
    # Same-origin state-changing requests that individual actions may cause, e.g. ["POST /api/notes"].
    # An action must also list the entry in its own `grants` for it to apply.
    requests: list[str] = Field(default_factory=list, max_length=50)

    @field_validator("requests")
    @classmethod
    def _check_requests(cls, v: list[str]) -> list[str]:
        out = []
        for entry in v:
            method, _, path = entry.strip().partition(" ")
            if method.upper() not in {"POST", "PUT", "PATCH", "DELETE"}:
                raise ValueError(f"requests entries must be 'POST|PUT|PATCH|DELETE /path': {entry!r}")
            if not path.startswith("/") or ".." in path or "?" in path or "#" in path or " " in path.strip():
                raise ValueError(f"requests entries need a plain absolute path: {entry!r}")
            out.append(f"{method.upper()} {path.strip()}")
        return out

    @field_validator("submit_forms")
    @classmethod
    def _check_paths(cls, v: list[str]) -> list[str]:
        for p in v:
            if not p.startswith("/") or ".." in p or "?" in p or "#" in p or "\\" in p:
                raise ValueError(f"submit_forms entries must be plain absolute paths: {p!r}")
        return v


class ProgressPolicy(BaseModel):
    """Stall/loop guard. The run pauses (needs review) instead of spinning."""

    model_config = ConfigDict(extra="forbid")

    # Consecutive state-changing actions (navigate/fill/click) with no observable page change.
    max_no_progress: int = Field(default=3, ge=1, le=20)
    # How often the same action may repeat from the same observed page state.
    max_repeats: int = Field(default=1, ge=0, le=20)


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_id: str
    type: ActionType
    target: str | None = Field(default=None, max_length=300)
    args: dict[str, Any] = Field(default_factory=dict)
    declared_risk: Literal["low", "medium", "high"] | None = None
    idempotent: bool | None = None
    expect: Postcondition | None = None
    # State-changing requests this action may cause; each must be in plan.permissions.requests.
    grants: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("action_id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        if not _ID_RE.match(v):
            raise ValueError("action_id must match [A-Za-z0-9_.-]{1,64}")
        return v

    @model_validator(mode="after")
    def _check_shape(self) -> Action:
        needs_target = {"fill", "click", "read_text", "assert_text"}
        if self.type in needs_target and not self.target:
            raise ValueError(f"{self.type} requires a target selector")
        if self.type == "navigate":
            if not isinstance(self.args.get("url"), str):
                raise ValueError("navigate requires args.url (string)")
            if self.target is not None:
                raise ValueError("navigate does not take a target")
        if self.type == "fill" and not isinstance(self.args.get("value"), str):
            raise ValueError("fill requires args.value (string)")
        if self.type == "assert_text" and not isinstance(self.args.get("contains"), str):
            raise ValueError("assert_text requires args.contains (string)")
        allowed_args = {
            "navigate": {"url"},
            "fill": {"value", "sensitive"},
            "click": set(),
            "read_text": set(),
            "assert_text": {"contains"},
        }[self.type]
        extra = set(self.args) - allowed_args
        if extra:
            raise ValueError(f"unknown args for {self.type}: {sorted(extra)}")
        return self

    def is_idempotent(self) -> bool:
        """Engine-side idempotency. A plan may only *downgrade* to non-idempotent."""
        default = self.type in {"navigate", "read_text", "assert_text", "fill"}
        if self.idempotent is False:
            return False
        return default


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    task_id: str
    allowed_origins: list[str] = Field(min_length=1)
    allowed_paths: list[str] = Field(default_factory=list)
    max_steps: int = Field(default=20, ge=1, le=HARD_MAX_STEPS)
    timeout_s: float = Field(default=60.0, gt=0, le=HARD_MAX_TIMEOUT_S)
    retry: RetryPolicy = Field(default_factory=RetryPolicy)
    budgets: Budgets = Field(default_factory=Budgets)
    permissions: Permissions = Field(default_factory=Permissions)
    progress: ProgressPolicy = Field(default_factory=ProgressPolicy)
    actions: list[Action] = Field(min_length=1)

    @field_validator("task_id")
    @classmethod
    def _check_task_id(cls, v: str) -> str:
        if not _ID_RE.match(v):
            raise ValueError("task_id must match [A-Za-z0-9_.-]{1,64}")
        return v

    @field_validator("allowed_origins")
    @classmethod
    def _check_origins(cls, v: list[str]) -> list[str]:
        out = []
        for o in v:
            parts = urlsplit(o)
            if parts.scheme not in {"http", "https"} or not parts.hostname:
                raise ValueError(f"origin must be http(s)://host[:port]: {o!r}")
            if parts.path not in {"", "/"} or parts.query or parts.fragment or parts.username:
                raise ValueError(f"origin must not contain path/query/credentials: {o!r}")
            out.append(normalize_origin(o))
        return out

    @model_validator(mode="after")
    def _unique_ids(self) -> Plan:
        ids = [a.action_id for a in self.actions]
        if len(ids) != len(set(ids)):
            raise ValueError("action_id values must be unique")
        granted = set(self.permissions.requests)
        for a in self.actions:
            norm = []
            for g in a.grants:
                method, _, path = g.strip().partition(" ")
                key = f"{method.upper()} {path.strip()}"
                if key not in granted:
                    raise ValueError(f"action {a.action_id} grant {g!r} is not in permissions.requests")
                if a.type not in {"click", "fill"}:
                    raise ValueError(f"action {a.action_id}: grants only apply to click/fill")
                norm.append(key)
            a.grants = norm
        return self


def normalize_origin(url: str) -> str:
    """Return scheme://host:port with default ports made explicit."""
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    port = parts.port or {"http": 80, "https": 443}.get(scheme, 0)
    return f"{scheme}://{host}:{port}"


class PlanError(Exception):
    pass


def load_plan(path: str | Path, substitutions: dict[str, str] | None = None) -> Plan:
    """Load a plan file. `substitutions` replaces ${NAME} placeholders before parsing."""
    return parse_plan(Path(path).read_text(encoding="utf-8"), substitutions)


def parse_plan(text: str, substitutions: dict[str, str] | None = None) -> Plan:
    """Parse plan JSON text. `substitutions` replaces ${NAME} placeholders before parsing."""
    for key, value in (substitutions or {}).items():
        text = text.replace("${" + key + "}", value)
    leftover = re.findall(r"\$\{([A-Z_]+)\}", text)
    if leftover:
        raise PlanError(f"unresolved placeholders: {sorted(set(leftover))} (use --fixture?)")
    try:
        return Plan.model_validate(json.loads(text))
    except json.JSONDecodeError as e:
        raise PlanError(f"plan is not valid JSON: {e}") from e
    except ValidationError as e:
        raise PlanError(f"plan failed schema validation:\n{e}") from e
