"""Claude API client with structured JSON output, shared by highlight detection
and Story Mode.

Each call logs latency, token usage and estimated cost. Models are configurable
(HIGHLIGHT_MODEL, STORY_MODEL); tests inject a fake with the same `complete` method.
"""

import json
import logging
import time
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# USD per million tokens: (input, output, cache read). Cache writes cost 1.25x input;
# cache reads use the published rate, else 0.1x input. Used for cost logging only.
PRICES = {
    "claude-fable-5-1": (10.0, 50.0, 0.25),
    "claude-opus-5-5": (4.0, 20.0, 0.20),
    "claude-opus-5": (5.0, 25.0, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0, 0.20),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}
# Models that accept the server-side `fallbacks: "default"` refusal fallback.
FALLBACK_MODELS = {"claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class InvalidOutput(ValueError):
    """The model's answer is unusable; the message is fed back on retry."""


class LLMUnavailable(RuntimeError):
    """The model could not be reached or the request was rejected (retryable job)."""


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    seconds: float = 0.0
    cost: float | None = 0.0
    models: set = field(default_factory=set)

    def add(self, model: str, usage, seconds: float):
        read = getattr(usage, "cache_read_input_tokens", None) or 0
        write = getattr(usage, "cache_creation_input_tokens", None) or 0
        self.calls += 1
        self.input_tokens += usage.input_tokens
        self.output_tokens += usage.output_tokens
        self.cache_read_tokens += read
        self.cache_write_tokens += write
        self.seconds += seconds
        self.models.add(model)
        price = PRICES.get(model)
        if price is None or self.cost is None:
            self.cost = None  # unknown model: report tokens only
        else:
            prompt, completion, cached = price
            self.cost += (
                usage.input_tokens * prompt
                + write * prompt * 1.25
                + read * cached
                + usage.output_tokens * completion
            ) / 1_000_000

    def summary(self) -> str:
        cost = f"${self.cost:.4f}" if self.cost is not None else "cost unknown"
        return (
            f"{self.calls} call(s), {self.seconds:.1f}s, {self.input_tokens} in "
            f"(+{self.cache_read_tokens} cached, +{self.cache_write_tokens} cache write), "
            f"{self.output_tokens} out, {cost}"
        )


class ClaudeModel:
    def __init__(
        self,
        model: str,
        effort: str = "high",
        fallbacks: str = "default",
        client=None,
        purpose: str = "Highlight",
        max_tokens: int = 16000,
    ):
        self.model, self.effort, self.fallbacks = model, effort, fallbacks
        self.purpose, self.max_tokens = purpose, max_tokens
        self._client = client
        self.usage = Usage()

    @property
    def client(self):
        if self._client is None:
            import anthropic

            # Credentials: ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN or an `ant auth login` profile.
            self._client = anthropic.Anthropic(max_retries=3)
        return self._client

    def complete(self, system: str, cached: str, variable: str, schema: dict, images=None) -> dict:
        """One structured-output request. `cached` (a transcript, a story) is a stable,
        cacheable prefix; `variable` (guidance, retry feedback) follows it. `images` are
        (media type, base64 data) pairs placed between the two (vision requests)."""
        import anthropic

        options = {}
        if self.fallbacks == "default" and self.model in FALLBACK_MODELS:
            options = {"betas": [FALLBACK_BETA], "fallbacks": "default"}
        started = time.monotonic()
        try:
            response = self.client.beta.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                system=system,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": cached,
                                "cache_control": {"type": "ephemeral"},
                            },
                            *[
                                {
                                    "type": "image",
                                    "source": {"type": "base64", "media_type": kind, "data": data},
                                }
                                for kind, data in images or []
                            ],
                            {"type": "text", "text": variable},
                        ],
                    }
                ],
                output_config={
                    "effort": self.effort,
                    "format": {"type": "json_schema", "schema": schema},
                },
                **options,
            )
        except anthropic.AuthenticationError as exc:
            raise LLMUnavailable(
                "Claude API authentication failed; set ANTHROPIC_API_KEY or run `ant auth login`."
            ) from exc
        except anthropic.BadRequestError as exc:
            raise LLMUnavailable(f"Claude API rejected the request: {exc.message}") from exc
        except anthropic.RateLimitError as exc:
            raise LLMUnavailable("Claude API rate limit reached; retry later.") from exc
        except anthropic.APIStatusError as exc:
            raise LLMUnavailable(f"Claude API error {exc.status_code}.") from exc
        except anthropic.APIConnectionError as exc:
            raise LLMUnavailable("Could not reach the Claude API.") from exc
        except TypeError as exc:
            # The SDK raises TypeError when no API key, token or `ant` profile exists.
            if "authentication" not in str(exc):
                raise
            raise LLMUnavailable(
                "No Claude API credentials: set ANTHROPIC_API_KEY (or HIGHLIGHT_MODEL=demo / "
                "STORY_MODEL=demo)."
            ) from exc
        elapsed = time.monotonic() - started
        served_by = getattr(response, "model", None) or self.model
        self.usage.add(served_by, response.usage, elapsed)
        logger.info(
            "%s LLM call: %s, %.1fs, %d in / %d out tokens (%d cached), stop=%s, req=%s",
            self.purpose,
            served_by,
            elapsed,
            response.usage.input_tokens,
            response.usage.output_tokens,
            getattr(response.usage, "cache_read_input_tokens", None) or 0,
            response.stop_reason,
            getattr(response, "_request_id", None),
        )
        if response.stop_reason == "refusal":
            category = getattr(getattr(response, "stop_details", None), "category", None)
            raise InvalidOutput(f"The model declined the request (category: {category}).")
        if response.stop_reason == "max_tokens":
            raise InvalidOutput("The answer was cut off; return fewer, shorter fields.")
        text = next((b.text for b in response.content if b.type == "text"), None)
        if text is None:
            raise InvalidOutput("No JSON answer was returned.")
        try:
            return json.loads(text)
        except ValueError as exc:
            raise InvalidOutput("The answer was not valid JSON.") from exc


def ask(llm, system: str, cached: str, guidance: str, accept, retry: str, failure=RuntimeError):
    """Call the model; on unusable output retry once, telling it what was wrong.

    `accept(data)` returns (result, issues); a None result rejects the answer and its
    issues are sent back using the `retry` template ({problems}). Raises `failure`.
    """
    problems = None
    for attempt in (1, 2):
        variable = guidance + (
            "\n\n" + retry.format(problems="\n".join(problems)) if problems else ""
        )
        try:
            result, issues = accept(llm.complete(system, cached, variable, schema=accept.schema))
        except InvalidOutput as exc:
            result, issues = None, [str(exc)]
        if result is not None:
            if issues:
                logger.info(
                    "Accepted %s output with notes: %s", llm_purpose(llm), "; ".join(issues)
                )
            return result
        problems = issues
        logger.warning(
            "%s output rejected (attempt %d): %s", llm_purpose(llm), attempt, "; ".join(issues)
        )
    raise failure("; ".join(problems))


def llm_purpose(llm) -> str:
    return getattr(llm, "purpose", "LLM")
