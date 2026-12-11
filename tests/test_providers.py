"""Each provider's scorer against a mocked HTTP API: request shape and response parsing."""

import json
from datetime import datetime, timezone

import httpx2
import pytest

from stockbot.config import Settings
from stockbot.scoring import ScoringError, make_scorer
from stockbot.scoring.schema import ArticleInput

ARTICLE = ArticleInput(1, "Apple beats", "s", "x" * 10_000, ("AAPL",), datetime(2026, 12, 2, 15, tzinfo=timezone.utc))
RESULT = {"assessments": [{"symbol": "AAPL", "sentiment": 3, "relevance": "primary", "event_type": "earnings",
                           "novelty": "new", "confidence": 0.8, "rationale": "Beat and raise."}]}


def _mock(response_json, sink):
    def handler(request):
        sink["url"] = str(request.url)
        sink["body"] = json.loads(request.content)
        return httpx2.Response(200, json=response_json)
    return httpx2.Client(transport=httpx2.MockTransport(handler))


def test_factory_defaults_and_errors():
    s = Settings(anthropic_api_key="k")
    sc = make_scorer(s)
    assert (sc.provider, sc.model_name, sc.max_content_chars) == ("anthropic", "claude-haiku-5-5", 4000)
    assert make_scorer(Settings(scorer_provider="mistral", mistral_api_key="k", scorer_model="mistral-large-latest")).model_name == "mistral-large-latest"
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        make_scorer(Settings(scorer_provider="openai"))
    with pytest.raises(RuntimeError, match="must be one of"):
        make_scorer(Settings(scorer_provider="bard", anthropic_api_key="k"))


def test_anthropic():
    from anthropic import Anthropic

    sink = {}
    sc = make_scorer(Settings(anthropic_api_key="k"))
    sc._client = Anthropic(api_key="k", http_client=_mock({
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
        "content": [{"type": "text", "text": json.dumps(RESULT)}],
        "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 10},
    }, sink))
    out = sc.assess(ARTICLE)
    assert out[0].sentiment == 3
    assert sink["url"].endswith("/v1/messages")
    assert sink["body"]["model"] == "claude-haiku-5-5"
    assert "untrusted" in sink["body"]["system"]
    assert len(sink["body"]["messages"][0]["content"]) < 5_000  # content capped at 4,000 chars


def test_anthropic_truncated_is_an_error():
    from anthropic import Anthropic

    sc = make_scorer(Settings(anthropic_api_key="k"))
    sc._client = Anthropic(api_key="k", http_client=_mock({
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
        "content": [{"type": "text", "text": '{"assessments": ['}],
        "stop_reason": "max_tokens", "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 2000},
    }, {}))
    with pytest.raises(ScoringError):
        sc.assess(ARTICLE)


def test_mistral():
    from mistralai.client import Mistral

    sink = {}
    sc = make_scorer(Settings(scorer_provider="mistral", mistral_api_key="k"))
    sc._client = Mistral(api_key="k", client=_mock({
        "id": "c1", "object": "chat.completion", "model": "mistral-small-latest", "created": 1,
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": json.dumps(RESULT)}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
    }, sink))
    out = sc.assess(ARTICLE)
    assert out[0].rationale == "Beat and raise."
    assert sink["url"].endswith("/v1/chat/completions")
    assert sink["body"]["temperature"] == 0
    assert sink["body"]["response_format"]["type"] == "json_schema"


def test_openai():
    from openai import OpenAI

    sink = {}
    sc = make_scorer(Settings(scorer_provider="openai", openai_api_key="k"))
    sc._client = OpenAI(api_key="k", http_client=_mock({
        "id": "resp_1", "object": "response", "created_at": 1, "status": "completed", "model": "gpt-5.4-nano",
        "output": [{"type": "message", "id": "m1", "status": "completed", "role": "assistant",
                    "content": [{"type": "output_text", "text": json.dumps(RESULT), "annotations": []}]}],
        "parallel_tool_calls": True, "tool_choice": "auto", "tools": [], "temperature": 0, "top_p": 1,
        "text": {"format": {"type": "json_schema", "name": "ArticleAssessment", "schema": {}, "strict": True}},
    }, sink))
    assert sc.assess(ARTICLE)[0].symbol == "AAPL"
    assert sink["body"]["text"]["format"]["strict"] is True
