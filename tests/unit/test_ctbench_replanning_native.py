"""The existing recovery slot gets current static-capture information, not a new policy."""

import asyncio
import json
import socket
import sys
from uuid import uuid4

import httpx
import openai
import pytest
from test_ctbench_indexed_evidence import COMMAND, DEVICE, QUESTION, LocalCapture, response

from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.ctbench.case import CTBenchCase
from anthill.ctbench.session import CTBenchEnvironment
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.network.vrp_topology import FACT, PLATFORM
from scripts.run_ctbench_indexed import run_case

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX private Scoping archive")


def test_no_progress_recovery_preserves_choices_and_names_already_observed_rows(
    tmp_path, monkeypatch
):
    def no_network(*_args, **_kwargs):
        pytest.fail("unexpected external network access")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    alternative = "display memory"
    local = LocalCapture()
    case = CTBenchCase(999, str(uuid4()), QUESTION)
    env = CTBenchEnvironment(
        local,
        999,
        {DEVICE: (COMMAND, alternative)},
        legacy_q1_fixture=False,
        observed_platforms={DEVICE: PLATFORM},
    )
    store = SQLiteDomainStore(tmp_path / "fixture.sqlite3")
    failures, recovery, ordinary = [], [], []
    scope_calls = 0

    def provider(request):
        nonlocal scope_calls
        assert (
            request.url.host == "fixture.invalid" and b"LOCAL_CAPTURE_MARKER" not in request.content
        )
        wire = json.loads(request.content)
        current = json.loads(wire["messages"][-1]["content"])
        system = wire["messages"][0]["content"]
        if not wire.get("tools"):
            return response(
                None,
                {
                    "goal": {
                        "symptoms": [
                            {
                                "symptom_id": "lab",
                                "description": "Check local state",
                                "object_hints": [DEVICE],
                            }
                        ]
                    },
                    "seed_hints": [DEVICE],
                },
            )
        observe = {
            "device": DEVICE,
            "command": COMMAND,
            "purpose": "Check this local reported state.",
        }
        if system.startswith("# Scoping Agent"):
            scope_calls += 1
            return (
                response("observe", observe)
                if scope_calls == 1
                else response("handoff", {"summary": "One local snapshot observed."})
            )
        assert system.startswith("# General Diagnosis Agent")
        view = current["context_pack"]
        catalog = view["authorized_investigation"]["static_replay"]
        assert catalog["commands_by_device"] == {DEVICE: [COMMAND, alternative]}
        [ref] = [
            row["evidence_id"]
            for row in view["evidence_summary"]
            if (row.get("fact") or {}).get("kind") == FACT
        ]
        if current.get("replanning"):
            tools = {entry["function"]["name"] for entry in wire["tools"]}
            assert {"verify", "observe", "respond"} <= tools
            assert catalog["observed_commands_by_device"] == {DEVICE: [COMMAND]}
            assert "not an independent sample" in catalog["observation_legend"]
            assert view["action_availability"]["verify"]["available"] is True
            assert view["investigation_progress"]["consecutive_no_progress"] >= 3
            assert current.get("final_turn") is False
            paths = view["investigation_progress"]["conditional_paths"]
            assert any(
                "unresolved precondition" in row and "competing explanation" in row for row in paths
            )
            assert any("observed_commands_by_device" in row for row in paths)
            assert any("different authorized source" in row for row in paths)
            recovery.append(current["diagnosis_revision"])
            return response(
                "respond",
                {
                    "decision": "partial",
                    "summary": "Only the local observation is established.",
                    "basis": [ref],
                    "unresolved": ["Independent path state is not established."],
                },
            )
        assert "observed_commands_by_device" not in catalog
        ordinary.append(current["diagnosis_revision"])
        if len(ordinary) == 1:
            return response(
                "hypothesize",
                {
                    "hypotheses": [
                        {
                            "mechanism": "The observed local condition may explain the symptom.",
                            "fault_targets": [DEVICE],
                            "rationale": "Compare current alternatives.",
                            "grounds": [ref],
                        }
                    ],
                },
            )
        assert len(ordinary) < 8
        # This is a deliberately repeated read. The unchanged Host reuse path
        # must retain the original observation rather than execute it again.
        return response("observe", observe)

    def checked(request):
        try:
            return provider(request)
        except Exception as exc:
            failures.append(exc)
            raise

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(
        openai,
        "AsyncOpenAI",
        lambda **kwargs: sdk(
            **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(checked))
        ),
    )
    result = asyncio.run(
        run_case(
            case,
            env,
            store,
            lambda trace: OpenAIStructuredModel(
                trace,
                api_key="fixture-local-no-credential",
                base_url="https://fixture.invalid/v1",
                model="fixture",
                deepseek_thinking=False,
            ),
        )
    )
    if failures:
        raise failures[0]
    assert len(recovery) == 1 and local.count == 1 and result.diagnostic_decision == "partial"
    assert any(event["kind"] == "diagnosis_read_reused" for event in result.diagnosis_trace)
    assert not any(event["kind"] == "verification_read" for event in result.diagnosis_trace)
