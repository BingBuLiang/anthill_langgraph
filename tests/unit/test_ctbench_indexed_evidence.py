"""Offline SDK/Host regression for typed evidence, not a benchmark or efficacy test."""

import asyncio
import json
import socket
import sys
from uuid import uuid4

import httpx
import openai
import pytest

from anthill.case.orchestration import context_projector
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.ctbench.case import CTBenchCase
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.knowledge.paper_kb.delivery import GUIDANCE_FIELD, PaperPlan
from anthill.network.vrp_topology import FACT, PLATFORM
from scripts.run_ctbench_indexed import run_case

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="private Scoping archive is verified on POSIX/WSL",
)

DEVICE = "LAB-EDGE"
COMMAND = "display ip interface brief"
CAPTURE = (
    "Interface IP Address/Mask Physical Protocol VPN\n"
    "GE1/0/19 192.0.2.12/24 up up --\n"
    "LOCAL_CAPTURE_MARKER\n"
)
QUESTION = (
    "Route fault output format: line. Fault root causes include: (1) control fault. If multiple items, report separately.\n"
    "Port fault output format: line. Fault root causes include: (1) port fault. If multiple items, report separately.\n"
    "The local interface state of LAB-EDGE is under investigation."
)


class LocalCapture:
    def __init__(self):
        self.count = 0

    async def request(self, route, params=None):
        if route.endswith("/health"):
            payload = {"status": "ok"}
        elif route.endswith("/get_devices_list"):
            payload = {"status": "success", "question_id": 999, "devices": [DEVICE], "device_count": 1}
        else:
            assert params == {"question_number": 999, "device_name": DEVICE, "command": COMMAND}
            self.count += 1
            payload = {
                "status": "success", "device_name": DEVICE, "command_executed": COMMAND,
                "result": CAPTURE,
            }
        return HTTPReply(200, json.dumps(payload).encode())


def response(tool, args):
    message = {"role": "assistant", "content": json.dumps(args) if tool is None else None}
    if tool:
        message["tool_calls"] = [{
            "id": "fixture-" + uuid4().hex[:12], "type": "function",
            "function": {"name": tool, "arguments": json.dumps(args)},
        }]
    return httpx.Response(200, json={
        "id": "local-only", "object": "chat.completion", "created": 1, "model": "fixture",
        "choices": [{
            "index": 0, "finish_reason": "tool_calls" if tool else "stop", "message": message,
        }],
    })


def dictionaries(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from dictionaries(child)
    elif isinstance(value, list):
        for child in value:
            yield from dictionaries(child)
    elif isinstance(value, str) and value[:1] in ("{", "["):
        try:
            data = json.loads(value)
        except ValueError:
            return
        yield from dictionaries(data)


@pytest.mark.parametrize(
    "variant", ["delivered", "raw_locator", "withheld_fact", "paper_fulltext", "paper_card"],
)
def test_indexed_evidence_citations(tmp_path, monkeypatch, variant):
    def deny_connect(*_args, **_kwargs):
        pytest.fail("the diagnostic fixture must not connect to any network")

    monkeypatch.setattr(socket.socket, "connect", deny_connect)
    monkeypatch.setattr(socket, "getaddrinfo", deny_connect)
    if variant == "withheld_fact":
        original_build = context_projector.build_context_pack

        def suppress_general_fact(**kwargs):
            kwargs["include_current_cli_facts"] = False
            return original_build(**kwargs)

        monkeypatch.setattr(context_projector, "build_context_pack", suppress_general_fact)

    case = CTBenchCase(999, str(uuid4()), QUESTION)
    client = LocalCapture()
    env = CTBenchEnvironment(
        client, 999, {DEVICE: (COMMAND,)}, legacy_q1_fixture=False,
        observed_platforms={DEVICE: PLATFORM},
    )
    store = SQLiteDomainStore(tmp_path / "fixture.sqlite3")
    refs, errors, packets = {}, set(), []
    provider_faults = []
    preview_seen = []
    general_turns = 0
    paper = (
        PaperPlan(
            variant.removeprefix("paper_"), "a" * 64, "b" * 64, ("sensors",), (),
            ("Compare independently acquired observations before drawing an inference.",),
            frozenset(),
        )
        if variant.startswith("paper_") else None
    )

    def mock(request):
        nonlocal general_turns
        assert request.url.host == "fixture.invalid"
        assert all(term not in request.content for term in (
            b"LOCAL_CAPTURE_MARKER", b"paper_method_guidance", b"kb.method.",
        ))
        packet = json.loads(request.content)
        packets.append(packet)
        workbench = json.loads(packet["messages"][-1]["content"])
        replay_catalog = workbench.get("context_pack", {}).get(
            "authorized_investigation", {},
        ).get("static_replay")
        if replay_catalog:
            assert replay_catalog["commands_by_device"] == {DEVICE: [COMMAND]}
            assert replay_catalog["projection_by_device"] == {
                DEVICE: {
                    "default": "ARCHIVE_ONLY",
                    "exceptions": {COMMAND: "NORMALIZED_FACTS_POSSIBLE"},
                },
            }
            preview_seen.append(True)
        guided = [row[GUIDANCE_FIELD] for row in dictionaries(packet) if GUIDANCE_FIELD in row]
        if guided:
            assert not packet["messages"][0]["content"].startswith("# Scoping Agent")
            assert paper is not None and guided == [paper.payload]
            final = json.loads(packet["messages"][-1]["content"])
            assert final["final_turn"] is False
            assert final["context_pack"][GUIDANCE_FIELD] == paper.payload
            assert GUIDANCE_FIELD not in final["context_pack"].get("evidence_summary", ())
        else:
            assert paper is None or general_turns == 0
        if not packet.get("tools"):
            return response(None, {
                "goal": {"symptoms": [{
                    "symptom_id": "fixture", "description": "Check one local interface",
                    "object_hints": [DEVICE],
                }]},
                "seed_hints": [DEVICE],
            })
        if packet["messages"][0]["content"].startswith("# Scoping Agent"):
            return response("handoff", {"summary": "Ready to check local state."})
        general_turns += 1
        if general_turns == 1:
            return response("observe", {
                "device": DEVICE, "command": COMMAND, "purpose": "Read the local interface state.",
            })
        for row in dictionaries(packet):
            if row.get("fact", {}).get("kind") == FACT:
                refs["typed"] = row["evidence_id"]
            if row.get("content_kind") == "RAW_CAPTURE":
                refs["raw"] = row["evidence_id"]
            if row.get("field_path") == "basis[0]" and row.get("code"):
                errors.add(row["code"])
        if general_turns == 2:
            if variant == "withheld_fact":
                assert "typed" not in refs
                with store.transaction(write=False) as tx:
                    [case_id] = tx.case_ids()
                    [fact] = [row for row in tx.evidence(case_id) if row.fact.get("kind") == FACT]
                ref = fact.evidence_id
            else:
                ref = refs["raw" if variant == "raw_locator" else "typed"]
            return response("respond", {
                "decision": "partial", "summary": "A local state was observed.",
                "basis": [ref], "unresolved": ["Remote state."],
            })
        return response("respond", {"decision": "abstain", "summary": "No citable conclusion."})

    def checked(request):
        try:
            return mock(request)
        except Exception as exc:
            provider_faults.append(exc)
            raise

    original_sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: original_sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(checked)),
    ))
    result = asyncio.run(run_case(case, env, store, lambda trace: OpenAIStructuredModel(
        trace, api_key="fixture-local-no-credential", base_url="https://fixture.invalid/v1",
        model="fixture", deepseek_thinking=False,
    ), paper_plan=paper))
    if provider_faults:
        raise provider_faults[0]
    assert packets and client.count == 1 and preview_seen
    recorded = [
        row for row in result.diagnosis_trace if row["kind"] == "paper_retrieval_confirmed"
    ]
    if paper is None:
        assert not recorded
    else:
        [row] = recorded
        assert row["payload"]["guidance_sha256"] == paper.digest
        assert GUIDANCE_FIELD not in result.model_dump_json()
    if variant == "delivered" or paper is not None:
        assert refs["typed"] != refs["raw"]
        assert result.diagnostic_decision == "partial"
        assert not errors
    else:
        assert result.diagnostic_decision == "abstain"
        assert errors == {"EVIDENCE_NOT_DELIVERED"}
