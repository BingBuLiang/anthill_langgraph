"""CTBench CLI scope, budget limits and offline cost reporting."""
import json
from types import SimpleNamespace

import pytest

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


@pytest.mark.parametrize("key,value", [
    ("ANTHILL_MAX_CONCURRENT_MODEL_CALLS", "0"), ("ANTHILL_MAX_CONCURRENT_MODEL_CALLS", "1.5"),
    ("CTBENCH_CASE_TIMEOUT_SECONDS", "0"), ("CTBENCH_CASE_CALL_LIMIT", "-1"),
    ("CTBENCH_CASE_TIMEOUT_SECONDS", ""), ("CTBENCH_CASE_TIMEOUT_SECONDS", "0.5"),
    ("CTBENCH_CASE_CALL_LIMIT_ENABLED", "off"), ("CTBENCH_CASE_DEADLINE_ENABLED", "maybe"),
    ("ANTHILL_POS_WINK", "invalid"),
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


def test_case_env_overrides(tmp_path, monkeypatch):
    config = tmp_path / "case.env"
    config.write_text(
        "CTBENCH_CASE_CALL_LIMIT=45\nCTBENCH_CASE_TIMEOUT_SECONDS=120\n"
        "CTBENCH_TOPOLOGY_SHOW=true\nCTBENCH_ARCHIVE_SDK=true\n"
        "CTBENCH_CASE_CALL_LIMIT_ENABLED=false\n"
        "verification_research=True\n"
    )
    monkeypatch.setenv("CTBENCH_CASE_CALL_LIMIT", "51")
    monkeypatch.setenv("ANTHILL_DIAGNOSE", "true")
    base = ["--dotenv", str(config), "--no-topology-show", "--no-archive-sdk"]

    def check(args, *_args, **_kwargs):
        assert not args.topology_show and not args.archive_sdk
        assert args.no_case_call_limit
        assert args.case_call_limit == 51 and args.case_timeout_seconds == 120
        return 0

    monkeypatch.setattr(run_ctbench, "_run_in_directory", check)
    assert run_ctbench.main(base) == 0


def test_disabling_runtime_deadline_fails_before_opening_a_case(tmp_path, monkeypatch, capsys):
    config = tmp_path / "case.env"
    config.write_text("CTBENCH_CASE_DEADLINE_ENABLED=false\n")
    directory = tmp_path / "run"
    monkeypatch.delenv("CTBENCH_CASE_DEADLINE_ENABLED", raising=False)
    assert run_ctbench.main(["--dotenv", str(config), "--run-dir", str(directory)]) == 2
    assert "CTBENCH_CASE_DEADLINE_ENABLED" in capsys.readouterr().err
    assert not directory.exists()


@pytest.mark.parametrize("boundary", ["calls", "deadline", "open_calls"])
@pytest.mark.parametrize("k", [1, 2, 4])
def test_ctbench_limits_and_usage_reporting(tmp_path, monkeypatch, boundary, k):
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
        if boundary != "calls":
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
        "ANTHILL_MAX_CONCURRENT_MODEL_CALLS": str(k),
        "CTBENCH_CASE_CALL_LIMIT_ENABLED": "false" if boundary == "open_calls" else "true",
        "verification_research": "true",
        "CTBENCH_INPUT_USD_PER_MTOK": "0.30", "CTBENCH_OUTPUT_USD_PER_MTOK": "1.20",
    })
    assert run_ctbench.main(["--question", "1", "--run-dir", str(directory)]) == 0
    assert len(sent) == 1
    audit = [json.loads(line) for line in (directory / "case-cost.jsonl").read_text().splitlines()]
    result = json.loads((directory / "offline.json").read_text())
    assert result["status"] == "STOPPED" and result["diagnosis_result"] is None
    assert [e["event"] for e in audit] == ["configured", "settled"]
    assert audit[1]["prompt_tokens"] == 10 and audit[1]["completion_tokens"] == 5
    assert audit[1]["spent_uncached_usd"] == "0.000009"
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


def test_cost_export_counts_known_usage_in_response_order(tmp_path):
    config = {"CTBENCH_INPUT_USD_PER_MTOK": "1", "CTBENCH_OUTPUT_USD_PER_MTOK": "2"}
    events = [
        {"kind": "provider_request", "payload": {"turn": "slow"}},
        {"kind": "provider_request", "payload": {"turn": "fast"}},
        {"kind": "provider_response", "payload": {
            "turn": "fast", "attempt": 1, "prompt_tokens": 10, "usage_tokens": 15,
        }},
        {"kind": "provider_response", "payload": {"turn": "unknown", "usage_tokens": None}},
        {"kind": "provider_response", "payload": {
            "turn": "slow", "attempt": 2, "prompt_tokens": 20, "usage_tokens": 30,
        }},
    ]
    run_ctbench._export_cost(tmp_path, config, events)
    _, first, unknown, last = [
        json.loads(row) for row in (tmp_path / "case-cost.jsonl").read_text().splitlines()
    ]
    assert first["turn"] == "fast" and first["spent_uncached_usd"] == "0.00002"
    assert unknown == {"event": "unknown", "turn": "unknown"}
    assert last["turn"] == "slow" and last["attempt"] == 2
    assert last["spent_uncached_usd"] == "0.00006"
