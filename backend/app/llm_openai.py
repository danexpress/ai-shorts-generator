"""OpenAI text models for highlight detection and Story Mode, as an alternative to
Claude. Selected with an `openai:` prefix, e.g. HIGHLIGHT_MODEL=openai:gpt-5.5 or
STORY_MODEL=openai:gpt-5.4-mini. Needs OPENAI_API_KEY (the same key as OpenAI images).

Same interface as ClaudeModel (`complete`, `usage`, `purpose`), using the Responses
API with a JSON-schema answer. Prices are not tracked, so logs report tokens only.
"""

import json
import logging
import time
from types import SimpleNamespace

import httpx

from .llm import InvalidOutput, LLMUnavailable, Usage

logger = logging.getLogger(__name__)

API = "https://api.openai.com/v1/responses"
PREFIX = "openai:"
# OpenAI reasoning effort takes low | medium | high; stronger settings map to high.
EFFORTS = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}


class OpenAIModel:
    def __init__(
        self,
        model: str,
        api_key: str,
        effort: str = "medium",
        purpose: str = "Highlight",
        max_tokens: int = 16000,
        http: httpx.Client | None = None,
    ):
        self.model, self.api_key = model, api_key
        self.effort = EFFORTS.get(effort, "medium")
        # Reasoning tokens count against the output limit, so leave room for them.
        self.purpose, self.max_tokens = purpose, max_tokens * 2
        self.http = http
        self.usage = Usage()

    def complete(self, system: str, cached: str, variable: str, schema: dict) -> dict:
        if not self.api_key:
            raise LLMUnavailable("Set OPENAI_API_KEY on the server to use OpenAI models.")
        body = {
            "model": self.model,
            "instructions": system,
            # The stable prefix comes first so OpenAI's automatic prompt cache can reuse it.
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": cached},
                        {"type": "input_text", "text": variable},
                    ],
                }
            ],
            "reasoning": {"effort": self.effort},
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "answer",
                    "schema": schema,
                    "strict": False,
                }
            },
            "max_output_tokens": self.max_tokens,
            "store": False,
        }
        client = self.http or httpx.Client(timeout=httpx.Timeout(600, connect=10))
        started = time.monotonic()
        try:
            response = client.post(
                API, headers={"Authorization": f"Bearer {self.api_key}"}, json=body
            )
        except httpx.HTTPError as exc:
            raise LLMUnavailable("Could not reach the OpenAI API.") from exc
        finally:
            if self.http is None:
                client.close()
        elapsed = time.monotonic() - started
        if response.status_code != 200:
            raise LLMUnavailable(error_message(response))
        try:
            data = response.json()
        except ValueError as exc:
            raise LLMUnavailable("The OpenAI API returned an unreadable answer.") from exc

        usage = data.get("usage") or {}
        cached_tokens = (usage.get("input_tokens_details") or {}).get("cached_tokens") or 0
        served_by = data.get("model") or self.model
        self.usage.add(
            served_by,
            SimpleNamespace(
                input_tokens=(usage.get("input_tokens") or 0) - cached_tokens,
                output_tokens=usage.get("output_tokens") or 0,
                cache_read_input_tokens=cached_tokens,
                cache_creation_input_tokens=0,
            ),
            elapsed,
        )
        logger.info(
            "%s LLM call: %s, %.1fs, %d in / %d out tokens (%d cached), status=%s, req=%s",
            self.purpose,
            served_by,
            elapsed,
            usage.get("input_tokens") or 0,
            usage.get("output_tokens") or 0,
            cached_tokens,
            data.get("status"),
            response.headers.get("x-request-id"),
        )
        if data.get("status") == "incomplete":
            reason = (data.get("incomplete_details") or {}).get("reason")
            if reason == "max_output_tokens":
                raise InvalidOutput("The answer was cut off; return fewer, shorter fields.")
            raise InvalidOutput(f"The model stopped early ({reason}).")
        parts = [
            part
            for item in data.get("output") or []
            if item.get("type") == "message"
            for part in item.get("content") or []
        ]
        if any(part.get("type") == "refusal" for part in parts):
            raise InvalidOutput("The model declined the request.")
        text = next((p.get("text") for p in parts if p.get("type") == "output_text"), None)
        if text is None:
            raise InvalidOutput("No JSON answer was returned.")
        try:
            return json.loads(text)
        except ValueError as exc:
            raise InvalidOutput("The answer was not valid JSON.") from exc


def error_message(response: httpx.Response) -> str:
    try:
        message = (response.json().get("error") or {}).get("message") or ""
    except (ValueError, AttributeError):
        message = ""
    status = response.status_code
    if status in (401, 403):
        return "OpenAI rejected the API key; check OPENAI_API_KEY."
    if status == 429:
        return f"OpenAI rate or spend limit reached; retry later. {message}".strip()
    if status >= 500:
        return f"OpenAI API error {status}; retry later."
    return f"OpenAI API rejected the request: {message or status}"


def build_llm(settings, model: str, effort: str, fallbacks: str, purpose: str, max_tokens: int):
    """A Claude model, or an OpenAI one when the model name starts with `openai:`."""
    if model.startswith(PREFIX):
        return OpenAIModel(
            model[len(PREFIX) :],
            settings.openai_api_key,
            effort,
            purpose=purpose,
            max_tokens=max_tokens,
        )
    from .llm import ClaudeModel

    return ClaudeModel(model, effort, fallbacks, purpose=purpose, max_tokens=max_tokens)
