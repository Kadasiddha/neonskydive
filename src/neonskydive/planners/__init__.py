"""Optional planners. Disabled by default; no model is contacted unless configured.

Config (TOML, passed with --config):

    [planner]
    provider = "neoncoder"          # disabled | fake | neoncoder | openai_compatible | anthropic
    model = "qwen2.5-coder-7b"
    base_url = "http://127.0.0.1:8080/v1"   # loopback = local; anything else = cloud
    api_key_env = "NEONCODER_API_KEY"       # name of an env var, never the key itself
    allow_cloud = false             # cloud also needs --allow-cloud on the command line
    max_calls = 2                   # per planning run (includes one repair attempt)
    max_tokens = 20000              # input + output, per planning run
    max_output_tokens = 2000
    timeout_s = 120
    json_mode = false               # send response_format=json_object (OpenAI-compatible)
    effort = "medium"               # anthropic only
    script = "tests/fixtures/planner/ok.json"  # fake only
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, fields
from pathlib import Path

from ..plans import Plan
from ..policy import Policy
from .base import (
    BudgetExceeded,
    Completion,
    PlannerError,
    Provider,
    ScopeViolation,
    Task,
    Usage,
    UsageMeter,
    build_plan,
    parse_actions,
)
from .context import SYSTEM_PROMPT, build_user_prompt

__all__ = [
    "BudgetExceeded", "Completion", "PlannerConfig", "PlannerError", "Provider", "ScopeViolation", "Task",
    "Usage",
    "disclosure", "load_config", "make_provider", "plan_task",
]

PROVIDERS = ("disabled", "fake", "neoncoder", "openai_compatible", "anthropic")


@dataclass
class PlannerConfig:
    provider: str = "disabled"
    model: str = ""
    base_url: str = ""
    api_key_env: str | None = None
    allow_cloud: bool = False
    max_calls: int = 2
    max_tokens: int = 20_000
    max_output_tokens: int = 2_000
    timeout_s: float = 120.0
    json_mode: bool = False
    effort: str = "medium"
    script: str | None = None

    def __post_init__(self) -> None:
        if self.provider not in PROVIDERS:
            raise PlannerError(f"unknown provider {self.provider!r}; choose from {', '.join(PROVIDERS)}")
        if not (1 <= self.max_calls <= 10):
            raise PlannerError("max_calls must be 1..10")
        if not (1 <= self.max_tokens <= 2_000_000) or not (1 <= self.max_output_tokens <= 128_000):
            raise PlannerError("token limits out of range")


def load_config(path: str | Path | None, **overrides: object) -> PlannerConfig:
    data: dict = {}
    if path is not None:
        with open(path, "rb") as f:
            doc = tomllib.load(f)
        unknown_top = set(doc) - {"planner"}
        if unknown_top:
            raise PlannerError(f"unknown config sections: {sorted(unknown_top)}")
        data = dict(doc.get("planner", {}))
        for k in ("api_key", "key", "token", "secret", "password"):
            if k in data:
                raise PlannerError("put secrets in an environment variable and name it in api_key_env")
        known = {f.name for f in fields(PlannerConfig)}
        if set(data) - known:
            raise PlannerError(f"unknown [planner] keys: {sorted(set(data) - known)}")
    data.update({k: v for k, v in overrides.items() if v is not None})
    return PlannerConfig(**data)


def make_provider(cfg: PlannerConfig, *, allow_cloud_flag: bool = False) -> Provider:
    if cfg.provider == "disabled":
        raise PlannerError("planner is disabled (set [planner] provider in a --config file)")
    if cfg.provider == "fake":
        from .fake import ScriptedProvider

        if not cfg.script:
            raise PlannerError("fake provider needs script = <path>")
        return ScriptedProvider.from_file(cfg.script)
    provider: Provider
    if cfg.provider == "neoncoder":
        from .openai_compat import NEONCODER_DEFAULT_BASE_URL, neoncoder_provider

        provider = neoncoder_provider(cfg.model or "default", cfg.base_url or NEONCODER_DEFAULT_BASE_URL,
                                      cfg.api_key_env, cfg.timeout_s)
    elif cfg.provider == "openai_compatible":
        from .openai_compat import OpenAICompatibleProvider

        if not cfg.base_url or not cfg.model:
            raise PlannerError("openai_compatible needs base_url and model")
        provider = OpenAICompatibleProvider(cfg.base_url, cfg.model, api_key_env=cfg.api_key_env,
                                            timeout_s=cfg.timeout_s, json_mode=cfg.json_mode)
    else:
        if not (cfg.allow_cloud and allow_cloud_flag):
            raise PlannerError("anthropic is a paid cloud provider: set allow_cloud = true and pass --allow-cloud")
        from .anthropic_provider import DEFAULT_MODEL, AnthropicProvider

        return AnthropicProvider(cfg.model or DEFAULT_MODEL, effort=cfg.effort, timeout_s=cfg.timeout_s)
    if not provider.is_local and not (cfg.allow_cloud and allow_cloud_flag):
        raise PlannerError("base_url is not loopback (cloud/remote): set allow_cloud = true and pass --allow-cloud")
    return provider


def disclosure(task: Task, provider: Provider, cfg: PlannerConfig, observation: str | None) -> str:
    """Say, before any model call, where the request goes and what it contains (no content is echoed)."""
    from ..evidence import redact_url
    from .context import MAX_OBSERVATION_CHARS

    where = getattr(provider, "base_url", None) or ("Anthropic API" if cfg.provider == "anthropic" else "in-process")
    if not provider.is_local:
        kind = "CLOUD (leaves this machine)"
    else:
        kind = "local (loopback)" if getattr(provider, "base_url", None) else "local (no network)"
    max_calls = min(cfg.max_calls, task.budgets.max_model_calls or cfg.max_calls)
    max_tokens = min(cfg.max_tokens, task.budgets.max_model_tokens or cfg.max_tokens)
    sent = [f"system prompt ({len(SYSTEM_PROMPT)} chars)",
            f"task goal ({len(task.goal)} chars), start_url, allowed_origins, max_steps, submit_forms"]
    if observation:
        sent.append(f"page text from start_url (redacted, at most {min(len(observation), MAX_OBSERVATION_CHARS)} chars)")
    else:
        sent.append("no page content")
    return (f"planner: {provider.name} -> {redact_url(str(where))} [{kind}]\n"
            f"  sends: {'; '.join(sent)}\n"
            f"  never sends: typed form values, API keys, cookies, evidence files\n"
            f"  limits: at most {max_calls} call(s), {max_tokens} tokens in total")


def plan_task(task: Task, provider: Provider, cfg: PlannerConfig,
              observation: str | None = None) -> tuple[Plan, Usage]:
    """Ask the provider for actions, then validate them like any untrusted plan."""
    max_calls = min(cfg.max_calls, task.budgets.max_model_calls or cfg.max_calls)
    max_tokens = min(cfg.max_tokens, task.budgets.max_model_tokens or cfg.max_tokens)
    meter = UsageMeter(max_calls=max_calls, max_tokens=max_tokens)
    user = build_user_prompt(task, observation)
    last_error: Exception | None = None
    while meter.usage.calls < meter.max_calls:
        meter.before_call()
        prompt = user if last_error is None else (
            f"{user}\n\nYour previous reply was rejected: {str(last_error)[:300]}. Reply again with valid JSON."
        )
        completion = provider.complete(SYSTEM_PROMPT, prompt,
                                       max_output_tokens=max(1, min(cfg.max_output_tokens, meter.remaining_tokens())))
        meter.after_call(completion)
        try:
            plan = build_plan(task, parse_actions(completion.text))
        except ScopeViolation:
            raise
        except PlannerError as e:
            last_error = e
            continue
        policy = Policy.for_plan(plan)
        denied = [(a.action_id, d.reason) for a in plan.actions if not (d := policy.check_static(a)).allowed]
        if denied:
            # Policy denials are not "repaired" by asking again: report them to the operator.
            raise PlannerError("planner proposed actions the policy denies: "
                               + "; ".join(f"{i}: {r}" for i, r in denied))
        return plan, meter.usage
    raise PlannerError(f"no valid plan after {meter.usage.calls} call(s): {last_error}")
