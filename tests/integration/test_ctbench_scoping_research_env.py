"""Offline checks for the opt-in CTBench research entry point."""

from argparse import Namespace
import json
from types import SimpleNamespace

import httpx
from openai import _base_client
import pytest

from anthill.agents.registry import AgentRoleRegistry
from scripts import run_ctbench as runner


@pytest.mark.parametrize(("scoping_only", "verification"), [(False, False), (True, False), (False, True)])
def test_original_command_loads_research_mode_from_dotenv(tmp_path, monkeypatch, scoping_only, verification):
    class ReachedDiagnosis(Exception):
        pass

    monkeypatch.delenv("scoping_research", raising=False)
    monkeypatch.delenv("scoping_research_max_requests", raising=False)
    monkeypatch.delenv("ANTHILL_DIAGNOSE", raising=False)
    monkeypatch.delenv("verification_research", raising=False)
    env = tmp_path / ".env"
    env.write_text(
        "ANTHILL_DIAGNOSE=true\nscoping_research=True\nscoping_research_max_requests=9\n"
        + ("verification_research=True\nscoping_wide_topology=True\n" if verification else "")
    )
    run_dir = tmp_path / "run"
    monkeypatch.setattr(runner, "_replay_environment", lambda *_: object())

    async def diagnose(args, case, store, config, environment, prefix, **kwargs):
        assert case.question_number == 37
        assert args.scoping_request_limit == 9
        assert kwargs["scoping_only"] is scoping_only
        assert kwargs["scoping_research"] is scoping_only
        assert kwargs["verification_research"] is (not scoping_only)
        limits = kwargs["scoping_limits"]
        assert limits.max_calls == 9 and limits.max_reads is None
        assert limits.wide_topology is verification
        assert dict(limits.case_reserve)
        assert (run_dir / "sdk").is_dir()
        raise ReachedDiagnosis

    monkeypatch.setattr(runner, "_diagnose", diagnose)
    with pytest.raises(ReachedDiagnosis):
        runner.main([
            "--question", "37", "--archive-sdk", "--dotenv", str(env), "--run-dir", str(run_dir),
            *(["--scoping-only"] if scoping_only else []),
        ])


@pytest.mark.parametrize(
    ("config", "only", "research", "limit"),
    [
        ({}, False, False, 8),
        ({"scoping_research": "False", "scoping_research_max_requests": "9"}, False, False, 8),
        ({"scoping_research": "True"}, False, True, 8),
        ({"scoping_research": "TRUE", "scoping_research_max_requests": "9"}, False, True, 9),
    ],
)
def test_scoping_settings(config, only, research, limit):
    args = Namespace(scoping_only=False, probe=None)
    runner._configure_scoping(args, config)
    assert (args.scoping_only, args.scoping_research, args.scoping_request_limit) == (only, research, limit)


@pytest.mark.parametrize("value", [None, "", "0", "-1", "unlimited"])
def test_research_does_not_accept_unbounded_request_limit(value):
    args = Namespace(scoping_only=False, probe=None)
    with pytest.raises(ValueError, match="positive integer"):
        runner._configure_scoping(
            args, {"scoping_research": "True", "scoping_research_max_requests": value},
        )


def test_scoping_research_does_not_combine_with_probe():
    args = Namespace(scoping_only=False, probe=("CORE", "cmd"))
    with pytest.raises(ValueError, match="cannot be combined"):
        runner._configure_scoping(args, {"scoping_research": "True"})


@pytest.mark.asyncio
async def test_research_outbound_guard_admits_ninth_send_but_blocks_tenth(tmp_path, monkeypatch):
    http = getattr(_base_client, "httpx2", httpx)
    endpoint = "https://mock.invalid/v1/chat/completions"
    sent = []

    async def no_network(transport, request):
        sent.append(request)
        return http.Response(200, json={})

    monkeypatch.setattr(http.AsyncHTTPTransport, "handle_async_request", no_network)
    args = Namespace(scoping_only=True, probe=None, model="deepseek-flash")
    config = {
        "scoping_research": "True",
        "scoping_research_max_requests": "9",
        "OPENAI_BASE_URL": "https://mock.invalid/v1",
    }
    runner._configure_scoping(args, config)

    def request():
        return http.Request("POST", endpoint, json={"model": "deepseek-flash", "tools": [{}]})

    with runner._scoping_sdk_guard(args, config, tmp_path, AgentRoleRegistry.from_package()):
        async with http.AsyncHTTPTransport() as transport:
            token = runner.model_delivery.set(SimpleNamespace(role="diagnosis.general_diagnosis"))
            try:
                with pytest.raises(http.ProtocolError):
                    await transport.handle_async_request(request())
            finally:
                runner.model_delivery.reset(token)

            token = runner.model_delivery.set(SimpleNamespace(role="diagnosis.scoping"))
            try:
                for _ in range(9):
                    await transport.handle_async_request(request())
                with pytest.raises(http.ProtocolError):
                    await transport.handle_async_request(request())
            finally:
                runner.model_delivery.reset(token)

    assert len(sent) == 9
    assert len(list((tmp_path / "sdk").glob("*-request.json"))) == 9
    denied = (tmp_path / "scoping-blocked.jsonl").read_text().splitlines()
    assert json.loads(denied[-1])["reserved_requests"] == 9


@pytest.mark.parametrize("mode", ["--scoping-only", "--probe", "invalid"])
def test_hva_research_rejects_conflicting_modes_before_run(tmp_path, monkeypatch, capsys, mode):
    monkeypatch.delenv("verification_research", raising=False)
    monkeypatch.delenv("scoping_research", raising=False)
    env = tmp_path / ".env"
    env.write_text("verification_research=" + ("maybe" if mode == "invalid" else "True") + "\n")
    run_dir = tmp_path / "run"
    unrelated = {"--scoping-only": [mode], "--probe": [mode, "CE", "show version"], "invalid": []}
    status = runner.main(["--question", "37", "--dotenv", str(env), "--run-dir", str(run_dir),
                          *unrelated[mode]])
    assert status == 2 and not run_dir.exists()
    assert "verification_research" in capsys.readouterr().err


@pytest.mark.parametrize(("flag", "value"), [
    ("--p1-stage", "verify"),
    ("--p1-max-paid-requests", "1"),
    ("--p1-run03-sdk", "historical/sdk"),
])
def test_retired_p1_options_are_refused_before_creating_run(tmp_path, capsys, flag, value):
    run_dir = tmp_path / "run"
    with pytest.raises(SystemExit) as rejected:
        runner.main(["--question", "1", "--run-dir", str(run_dir), flag, value])
    assert rejected.value.code == 2 and not run_dir.exists()
    assert f"unrecognized arguments: {flag}" in capsys.readouterr().err
