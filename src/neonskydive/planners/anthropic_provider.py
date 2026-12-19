"""Claude provider via the official `anthropic` SDK (optional extra: neonskydive[anthropic]).

Cloud and paid: disabled unless the config sets allow_cloud = true AND the CLI
gets --allow-cloud. Credentials come from the SDK's own resolution
(ANTHROPIC_API_KEY, or a profile from `ant auth login`); NeonSkydive never stores them.
Structured output constrains the reply to the planner JSON schema.
"""

from __future__ import annotations

from .base import PLANNER_OUTPUT_SCHEMA, Completion, PlannerError

DEFAULT_MODEL = "claude-opus-5-5"


class AnthropicProvider:
    name = "anthropic"
    is_local = False

    def __init__(self, model: str = DEFAULT_MODEL, *, effort: str = "medium", timeout_s: float = 120.0):
        try:
            import anthropic
        except ImportError as e:
            raise PlannerError("anthropic SDK not installed: pip install 'neonskydive[anthropic]'") from e
        self._anthropic = anthropic
        self.model = model
        self.effort = effort
        self.client = anthropic.Anthropic(timeout=timeout_s, max_retries=2)

    def complete(self, system: str, user: str, *, max_output_tokens: int) -> Completion:
        anthropic = self._anthropic
        try:
            response = self.client.beta.messages.create(
                model=self.model,
                max_tokens=max_output_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_config={"effort": self.effort,
                               "format": {"type": "json_schema", "schema": PLANNER_OUTPUT_SCHEMA}},
                # On a safety decline, let the API re-run on a fallback model chosen by category.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except anthropic.AuthenticationError as e:
            raise PlannerError("Anthropic authentication failed (run `ant auth login` or set ANTHROPIC_API_KEY)") from e
        except anthropic.RateLimitError as e:
            raise PlannerError("Anthropic rate limit; try later") from e
        except anthropic.APIStatusError as e:
            raise PlannerError(f"Anthropic API error HTTP {e.status_code}") from e
        except anthropic.APIConnectionError as e:
            raise PlannerError("Anthropic API unreachable") from e
        usage = response.usage
        if response.stop_reason == "refusal":
            raise PlannerError("model declined to plan this task (refusal)")
        if response.stop_reason == "max_tokens":
            raise PlannerError("planner output hit max_tokens; raise the token budget")
        text = next((b.text for b in response.content if b.type == "text"), "")
        return Completion(text=text, input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                          model=response.model, stop_reason=str(response.stop_reason))
