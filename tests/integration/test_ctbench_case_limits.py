"""CTBench CLI scope and fee safety without live egress."""
import json
from types import SimpleNamespace

import openai
import pytest
from openai import _base_client

from anthill.ctbench.sdk_audit import guard_case_model_cost
from scripts import run_ctbench


def test_open_case_limits_only_enter_end_to_end_ctbench(tmp_path, monkeypatch):
    config = tmp_path / "run.env"
    config.write_text("verification_research=True\n")
    got = []

    def run(args, *_args, **_kwargs):
        got.append(args)
        return 0

    monkeypatch.setattr(run_ctbench, "_run_in_directory", run)
    base = ["--question", "37", "--dotenv", str(config)]
    assert run_ctbench.main([*base, "--no-case-call-limit", "--no-case-deadline"]) == 0
    assert got[-1].no_case_call_limit and got[-1].no_case_deadline
    assert run_ctbench.main(base) == 0
    assert not got[-1].no_case_call_limit and not got[-1].no_case_deadline
    assert run_ctbench.main([*base, "--probe", "CE", "show ip route", "--no-case-deadline"]) == 2


@pytest.mark.parametrize("mode", ["cap", "missing_usage", "uncertain", "wrong_model", "wrong_host"])
async def test_cost_guard_never_releases_unverified_or_excess_spend(tmp_path, monkeypatch, mode):
    if (http := getattr(_base_client, "httpx2", None)) is None:
        import httpx as http
    hooks = {"request": [], "response": []}
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **_: SimpleNamespace(
        _client=SimpleNamespace(event_hooks=hooks),
    ))
    config = {
        "OPENAI_BASE_URL": "https://api.deepseek.com",
        "CTBENCH_MAX_MODEL_COST_USD": "0.322" if mode == "cap" else "1",
        "CTBENCH_INPUT_USD_PER_MTOK": "0.30",
        "CTBENCH_OUTPUT_USD_PER_MTOK": "1.20",
    }
    with guard_case_model_cost(tmp_path, config):
        openai.AsyncOpenAI()
        [before] = hooks["request"]
        [after] = hooks["response"]
        endpoint = "https://api.deepseek.com/chat/completions"

        def request(url=endpoint, model="deepseek-flash"):
            return http.Request("POST", url, json={"model": model, "max_tokens": 6000})

        if mode == "wrong_model" or mode == "wrong_host":
            url = "https://fixture.invalid/chat/completions" if mode == "wrong_host" else endpoint
            with pytest.raises(http.ProtocolError, match="MISMATCH|UNVERIFIED"):
                await before(request(
                    url,
                    "deepseek-v4-pro" if mode == "wrong_model" else "deepseek-flash",
                ))
        else:
            first = request()
            await before(first)
            if mode == "missing_usage":
                with pytest.raises(http.ProtocolError, match="USAGE_UNVERIFIED"):
                    await after(http.Response(200, json={}, request=first))
            elif mode == "cap":
                await after(http.Response(200, json={
                    "usage": {"prompt_tokens": 10_000, "completion_tokens": 100},
                }, request=first))
            code = "CTBENCH_CASE_COST_LIMIT|ACCOUNTING_UNAVAILABLE"
            with pytest.raises(http.ProtocolError, match=code):
                await before(request())
    log = [json.loads(line) for line in (tmp_path / "case-cost.jsonl").read_text().splitlines()]
    assert sum(row["event"] == "reserved" for row in log) == (0 if mode.startswith("wrong") else 1)
    assert log[-1]["event"] == "blocked"


async def test_cost_guard_blocks_the_second_real_sdk_transport_attempt(tmp_path, monkeypatch):
    if (http := getattr(_base_client, "httpx2", None)) is None:
        import httpx as http
    sdk = openai.AsyncOpenAI
    sent = []

    async def receive(request):
        sent.append(request)
        return http.Response(200, json={
            "id": "mock", "object": "chat.completion", "created": 1, "model": "deepseek-flash",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "Mock result."}}],
            "usage": {"prompt_tokens": 10_000, "completion_tokens": 100, "total_tokens": 10_100},
        })

    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs,
        http_client=http.AsyncClient(transport=http.MockTransport(receive), trust_env=False),
    ))
    with guard_case_model_cost(tmp_path, {
        "OPENAI_BASE_URL": "https://api.deepseek.com",
        "CTBENCH_MAX_MODEL_COST_USD": "0.322",
        "CTBENCH_INPUT_USD_PER_MTOK": "0.30",
        "CTBENCH_OUTPUT_USD_PER_MTOK": "1.20",
    }):
        async with openai.AsyncOpenAI(api_key="fixture", base_url="https://api.deepseek.com",
                                      max_retries=0) as client:
            args = {"model": "deepseek-flash", "max_tokens": 6000,
                    "messages": [{"role": "user", "content": "Mock test only."}]}
            result = await client.chat.completions.create(**args)
            assert result.usage.prompt_tokens == 10_000
            with pytest.raises(openai.APIConnectionError) as blocked:
                await client.chat.completions.create(**args)
            assert "CTBENCH_CASE_COST_LIMIT" in str(blocked.value.__cause__)
    assert len(sent) == 1
