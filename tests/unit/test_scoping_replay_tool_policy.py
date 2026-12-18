"""Offline SDK regression for static Scoping observations and raw policy."""

import asyncio
import json
import socket
import sys
from uuid import uuid4

import httpx
import openai
import pytest
from test_ctbench_indexed_evidence import CAPTURE, COMMAND, DEVICE, QUESTION, response

from anthill.case.application import VerificationCaseApplication
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.network import READ_CLI
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.native_tools import base_native_request, base_native_tool
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.knowledge.skills import builtin_diagnostic_skills
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.vrp_topology import FACT, PLATFORM
from scripts.run_ctbench_indexed import output_spec

TOPOLOGY_COMMAND = "display vlan"


class Capture:
    def __init__(self):
        self.actions = []

    async def request(self, route, params=None):
        if route.endswith("/health"):
            reply = {"status": "ok"}
        elif route.endswith("/get_devices_list"):
            reply = {
                "status": "success",
                "question_id": 999,
                "devices": [DEVICE],
                "device_count": 1,
            }
        else:
            command = params["command"]
            self.actions.append(command)
            reply = {
                "status": "success",
                "device_name": DEVICE,
                "command_executed": command,
                "result": CAPTURE if command == COMMAND else "VID Ports\n123 TG:GE1/0/19\n",
            }
        return HTTPReply(200, json.dumps(reply).encode())


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX private archive")
@pytest.mark.parametrize("allow_raw", [False, True])
def test_static_scoping_tool_matches_raw_policy(tmp_path, monkeypatch, allow_raw):
    def deny(*_args, **_kwargs):
        pytest.fail("unexpected network access")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    local = Capture()
    errors = []
    seen = {}
    scope_turns = 0
    forced_raw_attempt = False

    def handler(request):
        nonlocal scope_turns, forced_raw_attempt
        assert request.url.host == "fixture.invalid"
        if not allow_raw:
            assert b"LOCAL_CAPTURE_MARKER" not in request.content
        wire = json.loads(request.content)
        current = json.loads(wire["messages"][-1]["content"])
        tools = {item["function"]["name"]: item["function"] for item in wire.get("tools", [])}
        if not tools:
            return response(
                None,
                {
                    "goal": {
                        "symptoms": [
                            {
                                "symptom_id": "fixture",
                                "description": "Check local state.",
                                "object_hints": [DEVICE],
                            }
                        ]
                    },
                    "seed_hints": [DEVICE],
                },
            )
        if not wire["messages"][0]["content"].startswith("# Scoping Agent"):
            return response("respond", {"decision": "abstain", "summary": "End the fixture."})
        scope_turns += 1
        view = current["context_pack"]
        allowed = view.get("authorized_investigation", {})
        if scope_turns == 1:
            assert "observe" in tools and "explore" in tools
            assert ("look" in tools) == allow_raw
            if allow_raw:
                discriminators = tools["look"]["parameters"]["$defs"]["ScopingEvidenceRequest"]
                assert set(discriminators["discriminator"]["mapping"]) == {"search", "restore"}
                assert "structured_observe_options" not in allowed
            else:
                assert allowed["structured_observe_options"] == [
                    {"device": DEVICE, "command": COMMAND}
                ]
                assert "structured_observe_options" in tools["observe"]["description"]
            return response(
                "observe",
                {
                    "device": DEVICE,
                    "command": TOPOLOGY_COMMAND,
                    "purpose": "Orient within the known network.",
                },
            )
        if COMMAND not in local.actions:
            assert not any(
                row.get("fact", {}).get("kind") == FACT for row in view.get("evidence_summary", [])
            )
            capture = next(
                row for row in view["observation_summary"] if row.get("command") == TOPOLOGY_COMMAND
            )
            assert capture["normalization_status"] == "READY"
            if not allow_raw and not forced_raw_attempt:
                forced_raw_attempt = True
                assert "look" not in tools
                return response(
                    "look",
                    {
                        "request": {
                            "operation": "restore",
                            "observation_ids": [capture["observation_id"]],
                        }
                    },
                )
            selector = {"device": DEVICE, "command": COMMAND}
            if not allow_raw:
                assert allowed["structured_observe_options"] == [selector]
            return response(
                "observe", {**selector, "purpose": "Acquire actual local reported state."}
            )
        seen["handoff"] = True
        return response("handoff", {"summary": "A structured local fact was acquired."})

    def safe_handler(request):
        try:
            return handler(request)
        except Exception as exc:
            errors.append(exc)
            raise

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(
        openai,
        "AsyncOpenAI",
        lambda **kw: sdk(
            **kw,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(safe_handler)),
        ),
    )
    environment = CTBenchEnvironment(
        local,
        999,
        {DEVICE: (TOPOLOGY_COMMAND, COMMAND)},
        legacy_q1_fixture=False,
        observed_platforms={DEVICE: PLATFORM},
    )
    store = SQLiteDomainStore(tmp_path / "fixture.sqlite3")
    app = VerificationCaseApplication(
        environment=environment,
        capabilities=CapabilityRegistry(()),
        host_policy=HostPolicy(
            readable_devices=frozenset({DEVICE}), allowed_operations=frozenset({READ_CLI})
        ),
        domain_store=store,
        allow_model_raw_output=allow_raw,
        skill_registry=builtin_diagnostic_skills(),
        model_factory=lambda trace: OpenAIStructuredModel(
            trace,
            api_key="fixture-only-key",
            base_url="https://fixture.invalid/v1",
            model="fixture",
            deepseek_thinking=False,
        ),
    )
    result = asyncio.run(
        app.start(
            StartDiagnosisCommand(
                case_id="case:" + uuid4().hex,
                scenario_id=str(uuid4()),
                question=QUESTION,
                requested_read_devices={DEVICE},
                output_spec=output_spec(QUESTION),
            )
        )
    )
    if errors:
        raise errors[0]
    assert local.actions == [TOPOLOGY_COMMAND, COMMAND]
    trace = result.diagnosis_trace
    assert seen.get("handoff")
    with store.transaction(write=False) as tx:
        [case_id] = tx.case_ids()
        [fact] = [row for row in tx.evidence(case_id) if row.fact.get("kind") == FACT]
    assert any(
        e["kind"] == "scoping_result" and fact.evidence_id in e["payload"]["evidence_refs"]
        for e in trace
    )
    if not allow_raw:
        assert forced_raw_attempt
        assert any(
            e["kind"] == "scoping_tool_result" and e["payload"].get("code") == "TOOL_NOT_EXPOSED"
            for e in trace
        )


def test_shared_look_policy_agrees_between_schema_and_binding():
    definition = base_native_tool("look", allow_recall=True, allow_raw=False)["function"]
    mapping = definition["parameters"]["$defs"]["EvidenceAction"]["discriminator"]["mapping"]
    assert set(mapping) == {"recall"}
    assert (
        base_native_request(
            "look",
            {
                "request": {
                    "operation": "recall",
                    "target": {"kind": "observation", "ref": "obs:test"},
                },
            },
            allow_recall=True,
            allow_raw=False,
        ).operation
        == "recall"
    )
    with pytest.raises(ModelCallFailed) as denied:
        base_native_request(
            "look",
            {"request": {"operation": "restore", "observation_ids": ["obs:synthetic"]}},
            allow_recall=True,
            allow_raw=False,
        )
    assert denied.value.code == "LOOK_OPERATION_UNAVAILABLE"
