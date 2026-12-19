"""CTBench CLI scope and fee safety without live egress."""
import json
from types import SimpleNamespace

import openai
import pytest
from openai import _base_client

from anthill.experiments.cost_guard import guard_case_model_cost
from scripts import run_ctbench


def test_open_case_limits_only_enter_end_to_end_ctbench(tmp_path, monkeypatch):
    config = tmp_path / "run.env"
    config.write_text("verification_research=True\n")
    monkeypatch.setenv("ANTHILL_DIAGNOSE", "true")
    got = []

    def run(args, *_args, **_kwargs):
        got.append(args)
        return 0

    monkeypatch.setattr(run_ctbench, "_run_in_directory", run)
    base = ["--question", "37", "--dotenv", str(config)]
    assert run_ctbench.main([*base, "--no-case-call-limit"]) == 0
    assert got[-1].no_case_call_limit
    assert run_ctbench.main(base) == 0
    assert not got[-1].no_case_call_limit
    monkeypatch.setenv("CTBENCH_CASE_CALL_LIMIT", "0")
    assert run_ctbench.main(base) == 0
    assert got[-1].no_case_call_limit
    assert run_ctbench.main([*base, "--probe", "CE", "show ip route", "--no-case-call-limit"]) == 2


@pytest.mark.parametrize("mode", [
    "cap", "missing_usage", "uncertain", "wrong_model", "wrong_host", "wrong_query",
    "wrong_scheme", "wrong_port", "wrong_path", "wrong_credentials",
])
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

        if mode.startswith("wrong"):
            url = {
                "wrong_host": "https://api.deepseek.com.fixture.invalid/chat/completions",
                "wrong_query": endpoint + "?extra=1",
                "wrong_scheme": endpoint.replace("https:", "http:"),
                "wrong_port": endpoint.replace(".com/", ".com:8443/"),
                "wrong_path": endpoint + "/other",
                "wrong_credentials": endpoint.replace("://", "://fixture@"),
            }.get(mode, endpoint)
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
    ("ANTHILL_MAX_CONCURRENT_MODEL_CALLS", "0"), ("ANTHILL_MAX_CONCURRENT_MODEL_CALLS", "1.5"),
    ("CTBENCH_CASE_TIMEOUT_SECONDS", "0"), ("CTBENCH_CASE_CALL_LIMIT", "-1"),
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
        "CTBENCH_CASE_CALL_LIMIT_ENABLED=false\n"
        "verification_research=True\n"
    )
    monkeypatch.setenv("CTBENCH_CASE_CALL_LIMIT", "51")
    monkeypatch.delenv("CTBENCH_MAX_MODEL_COST_USD", raising=False)
    monkeypatch.setenv("ANTHILL_DIAGNOSE", "true")
    base = ["--dotenv", str(config), "--no-topology-show", "--no-archive-sdk"]
    with monkeypatch.context() as patch:
        def check(args, *_args, **_kwargs):
            assert not args.topology_show and not args.archive_sdk
            assert args.no_case_call_limit
            assert args.case_call_limit == 51 and args.case_timeout_seconds == 120
            return 0

        patch.setattr(run_ctbench, "_run_in_directory", check)
        assert run_ctbench.main(base) == 0
    assert run_ctbench.main([*base, "--run-dir", str(tmp_path / "run")]) == 2
    assert "CTBENCH_MAX_MODEL_COST_USD" in capsys.readouterr().err


def test_disabling_runtime_deadline_fails_before_opening_a_case(tmp_path, monkeypatch, capsys):
    config = tmp_path / "case.env"
    config.write_text("CTBENCH_CASE_DEADLINE_ENABLED=false\n")
    directory = tmp_path / "run"
    monkeypatch.delenv("CTBENCH_CASE_DEADLINE_ENABLED", raising=False)
    assert run_ctbench.main(["--dotenv", str(config), "--run-dir", str(directory)]) == 2
    assert "CTBENCH_CASE_DEADLINE_ENABLED" in capsys.readouterr().err
    assert not directory.exists()


@pytest.mark.parametrize("boundary", ["cost", "calls", "deadline"])
def test_finite_ctbench_limits_apply_independently(tmp_path, monkeypatch, boundary):
    """A finite call count must not switch off the configured pre-send USD cap."""
    from pathlib import Path
    from time import time

    import httpx

    from anthill.ctbench.client import CTBenchClient, HTTPReply
    from anthill.ctbench.session import capture_commands
    from anthill.host import loop

    directory = tmp_path / "offline"
    captures = Path(__file__).resolve().parents[2] / "CTBench_question" / "1"
    devices = sorted(capture_commands(captures))
    sent = []

    async def inventory(self, path, payload=None):
        if path == "/ip/health":
            return HTTPReply(200, b'{"status":"ok"}')
        assert path == "/ip/api/agent/get_devices_list"
        return HTTPReply(200, json.dumps({
            "status": "success", "question_id": 1, "devices": devices, "device_count": len(devices),
        }).encode())

    async def respond(request):
        sent.append(request)
        if boundary == "deadline":
            monkeypatch.setattr(loop, "time", lambda: time() + 120)
        return httpx.Response(200, json={
            "id": "mock", "model": "deepseek-flash", "object": "chat.completion", "created": 1,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "No further actions."}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        })

    class OfflineClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(**kwargs, transport=httpx.MockTransport(respond))

    monkeypatch.setattr(CTBenchClient, "request", inventory)
    monkeypatch.setattr(httpx, "AsyncClient", OfflineClient)
    monkeypatch.setattr(run_ctbench, "load_pipeline_config", lambda _: {
        "OPENAI_API_KEY": "offline-cost-fixture", "OPENAI_BASE_URL": "https://api.deepseek.com",
        "ANTHILL_MODEL_CONTEXT_TOKENS": "65536", "CTBENCH_CASE_TIMEOUT_SECONDS": "60",
        "CTBENCH_CASE_CALL_LIMIT": "1" if boundary == "calls" else "10",
        "CTBENCH_MAX_MODEL_COST_USD": "0.01" if boundary == "cost" else "1",
        "CTBENCH_INPUT_USD_PER_MTOK": "0.30", "CTBENCH_OUTPUT_USD_PER_MTOK": "1.20",
    })
    assert run_ctbench.main(["--question", "1", "--run-dir", str(directory)]) == 0
    assert len(sent) == (0 if boundary == "cost" else 1)
    audit = [json.loads(line) for line in (directory / "case-cost.jsonl").read_text().splitlines()]
    result = json.loads((directory / "offline.json").read_text())
    assert result["status"] == "STOPPED" and result["diagnosis_result"] is None
    if boundary == "cost":
        assert audit[-1]["code"] == "CTBENCH_CASE_COST_LIMIT" and audit[-1]["attempts"] == 0
    else:
        assert [e["event"] for e in audit] == ["configured", "reserved", "settled"]
        reason = "BUDGET_EXHAUSTED" if boundary == "calls" else "CASE_DEADLINE_REACHED"
        assert result["termination"]["reason_code"] == reason


@pytest.mark.parametrize("limit", [None, 2, 4])
async def test_ctbench_concurrency_reaches_application(tmp_path, monkeypatch, limit):
    args = SimpleNamespace(archive_sdk=None, topology_show=None, probe=None, no_case_call_limit=False)
    config = {"OPENAI_API_KEY": "offline", "ANTHILL_MODEL_CONTEXT_TOKENS": "65536"}
    if limit:
        config["ANTHILL_MAX_CONCURRENT_MODEL_CALLS"] = str(limit)
    run_ctbench._configure_case(args, config)

    async def inspect(self, command):
        return self._max_concurrent_model_calls

    monkeypatch.setattr(run_ctbench.VerificationCaseApplication, "start", inspect)
    question = "\n".join(
        f"{family} fault output format: Fault root causes include: (1) Missing. If multiple"
        for family in ("Route", "Port")
    )
    result = await run_ctbench._diagnose(
        args, SimpleNamespace(question=question, excluded_fault_devices=[]),
        run_ctbench.SQLiteDomainStore(tmp_path / "case.db"), config,
        SimpleNamespace(command_catalog={"EXAMPLE": {}}), "offline",
    )
    assert result == (limit or 1)
