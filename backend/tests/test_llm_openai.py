import json
from types import SimpleNamespace

import httpx
import pytest

from app.highlights import build_model
from app.llm import ClaudeModel, InvalidOutput, LLMUnavailable
from app.llm_openai import OpenAIModel, build_llm


def client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def answer(payload, **extra):
    return {
        "model": "gpt-5.5-2026-04-23",
        "status": "completed",
        "output": [
            {"type": "reasoning", "summary": []},
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(payload)}]},
        ],
        "usage": {
            "input_tokens": 1200,
            "output_tokens": 300,
            "input_tokens_details": {"cached_tokens": 1000},
        },
        **extra,
    }


def test_openai_model_sends_a_json_schema_request_and_parses_the_answer():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=answer({"clips": [1]}))

    model = OpenAIModel("gpt-5.5", "sk-test", "xhigh", max_tokens=100, http=client(handler))
    schema = {"type": "object", "properties": {"clips": {"type": "array"}}}

    assert model.complete("system", "transcript", "guidance", schema) == {"clips": [1]}
    body = seen["body"]
    assert seen["auth"] == "Bearer sk-test"
    assert body["model"] == "gpt-5.5" and body["instructions"] == "system"
    assert [p["text"] for p in body["input"][0]["content"]] == ["transcript", "guidance"]
    assert body["reasoning"] == {"effort": "high"}
    assert body["text"]["format"]["schema"] == schema
    assert body["max_output_tokens"] == 200 and body["store"] is False
    assert (model.usage.input_tokens, model.usage.cache_read_tokens) == (200, 1000)
    assert model.usage.output_tokens == 300 and model.usage.cost is None


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (
            {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
            "cut off",
        ),
        ({"output": [{"type": "message", "content": [{"type": "refusal"}]}]}, "declined"),
        ({"output": []}, "No JSON"),
        (
            {"output": [{"type": "message", "content": [{"type": "output_text", "text": "x"}]}]},
            "not valid JSON",
        ),
    ],
)
def test_unusable_answers_are_invalid_output(data, message):
    model = OpenAIModel(
        "gpt-5.5", "sk", http=client(lambda r: httpx.Response(200, json={**answer({}), **data}))
    )
    with pytest.raises(InvalidOutput, match=message):
        model.complete("s", "c", "v", {})


@pytest.mark.parametrize(
    ("status", "message"),
    [(401, "API key"), (429, "limit"), (500, "retry later"), (400, "bad schema")],
)
def test_http_errors_are_retryable_unavailability(status, message):
    reply = httpx.Response(status, json={"error": {"message": "bad schema"}})
    model = OpenAIModel("gpt-5.5", "sk", http=client(lambda r: reply))
    with pytest.raises(LLMUnavailable, match=message):
        model.complete("s", "c", "v", {})


def test_missing_key_is_reported_without_a_request():
    with pytest.raises(LLMUnavailable, match="OPENAI_API_KEY"):
        OpenAIModel("gpt-5.5", "").complete("s", "c", "v", {})


def test_the_model_name_picks_the_provider():
    settings = SimpleNamespace(
        openai_api_key="sk",
        highlight_model="openai:gpt-5.4-mini",
        highlight_effort="medium",
        highlight_fallbacks="default",
    )
    model = build_model(settings)
    assert isinstance(model, OpenAIModel) and model.model == "gpt-5.4-mini"
    claude = build_llm(settings, "claude-sonnet-5-5", "medium", "default", "Story", 8000)
    assert isinstance(claude, ClaudeModel) and claude.purpose == "Story"
