"""Exercise the current production CTBench egress guard with the real SDK and an inert wire."""

import json

import openai
import pytest
from openai import _base_client

from anthill.experiments.cost_guard import guard_case_model_cost


@pytest.mark.parametrize(("mutation", "expected", "sent_count"), [
    ("stream", "REQUEST_UNVERIFIED", 0),
    ("multiple_choices", "REQUEST_UNVERIFIED", 0),
    ("invalid_output_limit", "REQUEST_UNVERIFIED", 0),
    ("unknown_usage", "USAGE_UNVERIFIED", 1),
    ("out_of_bound_usage", "USAGE_UNVERIFIED", 1),
    ("provider_failure", "USAGE_UNVERIFIED", 1),
])
async def test_unaccountable_sdk_request_or_usage_freezes_all_later_egress(
    tmp_path, monkeypatch, mutation, expected, sent_count,
):
    if (http := getattr(_base_client, "httpx2", None)) is None:
        import httpx as http
    constructor = openai.AsyncOpenAI
    dispatched = []

    async def receive(request):
        dispatched.append(request)
        payload = {
            "id": "fixture", "created": 1, "object": "chat.completion",
            "model": "deepseek-flash",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "Mock only."}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 30, "total_tokens": 130},
        }
        if mutation == "unknown_usage":
            payload.pop("usage")
        if mutation == "out_of_bound_usage":
            payload["usage"]["completion_tokens"] = 301
        return http.Response(503 if mutation == "provider_failure" else 200, json=payload)

    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: constructor(
        **kwargs, http_client=http.AsyncClient(transport=http.MockTransport(receive), trust_env=False),
    ))
    base = "https://api.deepseek.com"
    approved = {"model": "deepseek-flash", "max_tokens": 300,
                "messages": [{"role": "user", "content": "Inert offline test."}]}
    change = {
        "stream": {"stream": True},
        "multiple_choices": {"n": 2},
        "invalid_output_limit": {"max_tokens": 384001},
    }.get(mutation, {})
    original = approved | change
    with guard_case_model_cost(tmp_path, {
        "OPENAI_BASE_URL": base,
        "CTBENCH_MAX_MODEL_COST_USD": "1",
        "CTBENCH_INPUT_USD_PER_MTOK": "0.30",
        "CTBENCH_OUTPUT_USD_PER_MTOK": "1.20",
    }):
        async with openai.AsyncOpenAI(api_key="offline-test-only", base_url=base, max_retries=0) as sdk:
            with pytest.raises(openai.APIConnectionError) as rejected:
                await sdk.chat.completions.create(**original)
            assert expected in str(rejected.value.__cause__)
            with pytest.raises(openai.APIConnectionError) as frozen:
                await sdk.chat.completions.create(**approved)
            assert "ACCOUNTING_UNAVAILABLE" in str(frozen.value.__cause__)

    assert len(dispatched) == sent_count
    events = [json.loads(row) for row in (tmp_path / "case-cost.jsonl").read_text().splitlines()]
    assert sum(row["event"] == "reserved" for row in events) == sent_count
    assert not any(row["event"] == "settled" for row in events)
    assert all(row.get("spent_usd", "0") == "0" for row in events)
    assert "offline-test-only" not in json.dumps(events)
