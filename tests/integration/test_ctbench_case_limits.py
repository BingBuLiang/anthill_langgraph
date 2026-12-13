"""CTBench CLI scope and fee safety without live egress."""
import json
from types import SimpleNamespace

import openai
import pytest
from openai import _base_client

from anthill.agents.registry import AgentRoleRegistry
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


@pytest.mark.parametrize("key,value", [
    ("CTBENCH_CASE_CALL_LIMIT", "0"), ("CTBENCH_CASE_CALL_LIMIT", "-1"),
    ("CTBENCH_CASE_TIMEOUT_SECONDS", ""), ("CTBENCH_CASE_TIMEOUT_SECONDS", "0.5"),
    ("CTBENCH_CASE_CALL_LIMIT_ENABLED", "off"), ("CTBENCH_CASE_DEADLINE_ENABLED", "maybe"),
    ("CTBENCH_TOPOLOGY_SHOW", "2"), ("CTBENCH_ARCHIVE_SDK", "invalid"),
])
def test_invalid_case_config_fails_before_run(tmp_path, monkeypatch, capsys, key, value):
    monkeypatch.delenv(key, raising=False)
    config = tmp_path / "case.env"
    config.write_text(f"{key}={value}\n")
    directory = tmp_path / "run"
    assert run_ctbench.main(["--dotenv", str(config), "--run-dir", str(directory)]) == 2
    assert key in capsys.readouterr().err
    assert not directory.exists()


def test_case_env_overrides_and_guard(tmp_path, monkeypatch, capsys):
    config = tmp_path / "case.env"
    config.write_text(
        "CTBENCH_CASE_CALL_LIMIT=45\nCTBENCH_CASE_TIMEOUT_SECONDS=120\n"
        "CTBENCH_TOPOLOGY_SHOW=true\nCTBENCH_ARCHIVE_SDK=true\n"
        "CTBENCH_CASE_DEADLINE_ENABLED=false\nCTBENCH_CASE_CALL_LIMIT_ENABLED=false\n"
        "verification_research=True\n"
    )
    monkeypatch.setenv("CTBENCH_CASE_CALL_LIMIT", "51")
    monkeypatch.delenv("CTBENCH_MAX_MODEL_COST_USD", raising=False)
    monkeypatch.setenv("ANTHILL_DIAGNOSE", "true")
    base = ["--dotenv", str(config), "--no-topology-show", "--no-archive-sdk"]
    with monkeypatch.context() as patch:
        def check(args, *_args, **_kwargs):
            assert not args.topology_show and not args.archive_sdk
            assert args.no_case_call_limit and args.no_case_deadline
            assert args.case_call_limit == 51 and args.case_timeout_seconds == 120
            return 0

        patch.setattr(run_ctbench, "_run_in_directory", check)
        assert run_ctbench.main(base) == 0
    assert run_ctbench.main([*base, "--run-dir", str(tmp_path / "run")]) == 2
    assert "CTBENCH_MAX_MODEL_COST_USD" in capsys.readouterr().err


def test_backend_respects_bound_case_deadline_beyond_standalone_default():
    from time import monotonic

    from anthill.host.budget import BudgetLedger
    from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
    from anthill.contracts.enums import BudgetResource

    model = run_ctbench.CTBenchModel(
        DiagnosisTrace("case:custom-timeout", None), api_key="fixture", base_url="https://fixture.invalid/v1",
        model="fixture", deepseek_thinking=False, replay_guidance="",
        roles=AgentRoleRegistry.from_package(),
    )
    model.bind_case_budget(BudgetLedger({BudgetResource.LLM_CALL: 83}), monotonic() + 720)
    assert 700 < model.remaining_seconds() <= 720
    assert model.remaining_calls() == 83
