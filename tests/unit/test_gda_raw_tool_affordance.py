"""SDK controls for exact GDA archive-policy tool exposure."""
import asyncio
import json
import socket
import sys
from uuid import uuid4

import httpx
import openai
import pytest
from test_ctbench_indexed_evidence import COMMAND, DEVICE, QUESTION, LocalCapture, response

from anthill.case.application import VerificationCaseApplication
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.ctbench.session import CTBenchEnvironment
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.knowledge.skills import builtin_diagnostic_skills
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.vrp_topology import FACT, PLATFORM
from scripts.run_ctbench_indexed import output_spec

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX private interaction archive")


@pytest.mark.parametrize(
    ("raw_authorized", "recovery"),
    [(False, False), (True, False), (False, True), (True, True)],
    ids=["denied", "allowed", "recovery-no-raw", "recovery-raw"],
)
def test_gda_archive_policy_is_reflected_in_actual_sdk_menu(
    tmp_path, monkeypatch, raw_authorized, recovery,
):
    def network(*_args, **_kwargs):
        pytest.fail("synthetic SDK fixture must not connect to any network")

    monkeypatch.setattr(socket.socket, "connect", network)
    monkeypatch.setattr(socket, "getaddrinfo", network)
    client = LocalCapture()
    env = CTBenchEnvironment(
        client, 999, {DEVICE: (COMMAND,)}, legacy_q1_fixture=False,
        observed_platforms={DEVICE: PLATFORM},
    )
    store = SQLiteDomainStore(tmp_path / "fixture.sqlite3")
    general_turns = 0
    fixture_errors = []
    offered_tools = []
    replanned, commits = [], []

    def provider(request):
        nonlocal general_turns
        assert request.url.host == "fixture.invalid"
        if not raw_authorized:
            assert b"LOCAL_CAPTURE_MARKER" not in request.content
        data = json.loads(request.content)
        work = json.loads(data["messages"][-1]["content"])
        msg = data["messages"][0]["content"]
        if not data.get("tools"):
            return response(None, {
                "goal": {"symptoms": [{
                    "symptom_id": "fixture", "description": "Observe one local interface.",
                    "object_hints": [DEVICE],
                }]},
                "seed_hints": [DEVICE],
            })
        if msg.startswith("# Scoping Agent"):
            return response("handoff", {"summary": "Observe a relevant local state."})
        assert msg.startswith("# General Diagnosis Agent")
        general_turns += 1
        view = work["context_pack"]
        tools = {tool["function"]["name"]: tool["function"] for tool in data["tools"]}
        offered_tools.append(tools)
        assert view["evidence_access_options"]["raw_text_authorized"] is raw_authorized
        assert {"look", "explore", "observe", "respond"} <= tools.keys()
        look_ops = (
            tools["look"]["parameters"]["$defs"]["EvidenceAction"]["discriminator"]["mapping"]
        )
        assert set(look_ops) == (
            {"search", "restore", "recall"} if raw_authorized else {"recall"}
        )
        assert (
            "NORMALIZED_FACTS_POSSIBLE" in tools["observe"]["description"]
        ) is not raw_authorized
        guidance = work.get("required_next_action", "")
        if not work.get("replanning"):
            assert "No current hypothesis is registered" not in guidance
        if general_turns == 1:
            return response("explore", {"mode": "LIST_DEVICES"})
        if general_turns == 2:
            return response("observe", {
                "device": DEVICE, "command": COMMAND, "purpose": "Read the local interface state.",
            })
        [fact] = [
            row for row in view["evidence_summary"] if row["fact"].get("kind") == FACT
        ]
        if recovery:
            if work.get("replanning"):
                replanned.append(work["diagnosis_revision"])
                assert "verify" not in tools and not work["committed_hypothesis_refs"]
                assert "hypothesize" in tools and fact["epoch_match"] == "MATCH" and fact["active"]
                if raw_authorized:
                    assert "No current hypothesis is registered" not in guidance
                else:
                    assert "No current hypothesis is registered" in guidance
                    assert "verify is not available yet" in guidance
                    assert "call hypothesize with its delivered grounds" in guidance
                    assert "one open condition" in guidance
                    assert "specific needed item missing from this request" in guidance
                    assert "partial finding or abstain" in guidance
                return response("hypothesize", {"hypotheses": [{
                    "mechanism": "The observed local state may account for the symptom.",
                    "rationale": "One comparison is still missing.",
                    "fault_targets": [DEVICE],
                    "grounds": [fact["evidence_id"]],
                }]})
            if work["committed_hypothesis_refs"]:
                assert len(replanned) == 1 and "verify" in tools
                commits.extend(work["committed_hypothesis_refs"])
                return response("respond", {
                    "decision": "partial", "summary": "One local observation is established.",
                    "basis": [fact["evidence_id"]], "hypotheses": commits,
                    "unresolved": ["One independently checked condition remains open."],
                })
            assert general_turns < 10
            return response("look", {
                "request": {"operation": "recall", "target": {
                    "kind": "observation", "ref": fact["observation_id"],
                }},
            })
        if general_turns == 3:
            # Deliberately submit even in recall-only mode to prove the
            # non-exposed operation cannot reach archive access.
            return response("look", {
                "request": {
                    "operation": "search", "observation_ids": [fact["observation_id"]],
                    "query": "Interface",
                },
            })
        if general_turns == 4 and not raw_authorized:
            return response("look", {
                "request": {
                    "operation": "recall",
                    "target": {"kind": "observation", "ref": fact["observation_id"]},
                },
            })
        return response("respond", {
            "decision": "partial", "summary": "Only a local observation is established.",
            "basis": [fact["evidence_id"]], "unresolved": ["A second observation is missing."],
        })

    def checked(request):
        try:
            return provider(request)
        except Exception as exc:
            fixture_errors.append(exc)
            raise

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(
        openai, "AsyncOpenAI",
        lambda **kwargs: sdk(
            **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(checked)),
        ),
    )
    app = VerificationCaseApplication(
        environment=env,
        capabilities=CapabilityRegistry(()),
        host_policy=HostPolicy(
            readable_devices=frozenset({DEVICE}), allowed_operations=frozenset({"READ_CLI"}),
        ),
        domain_store=store,
        allow_model_raw_output=raw_authorized,
        model_factory=lambda trace: OpenAIStructuredModel(
            trace, api_key="local-mock-only", base_url="https://fixture.invalid/v1",
            model="fixture", deepseek_thinking=False,
        ),
        skill_registry=builtin_diagnostic_skills(),
    )
    result = asyncio.run(app.start(StartDiagnosisCommand(
        case_id=f"case:fixture:{uuid4().hex}", scenario_id=f"fixture:{uuid4().hex}",
        question=QUESTION, requested_read_devices={DEVICE}, output_spec=output_spec(QUESTION),
    )))
    if fixture_errors:
        raise fixture_errors[0]
    assert result.diagnostic_decision == "partial" and client.count == 1
    if recovery:
        assert len(replanned) == len(commits) == 1
        assert any(event["kind"] == "cognition_committed" for event in result.diagnosis_trace)
        assert len([
            event for event in result.diagnosis_trace if event["kind"] == "evidence_access"
            and event["payload"]["operation"] == "recall"
        ]) >= 3
        return
    assert len(offered_tools) == (4 if raw_authorized else 5)
    trace = result.diagnosis_trace
    accesses = [
        event["payload"] for event in trace if event["kind"] == "evidence_access"
        and event["payload"]["actor"].startswith("diagnosis.general:")
    ]
    assert [row["operation"] for row in accesses] == (
        ["query_topology", "search"] if raw_authorized else ["query_topology", "recall"]
    )
    assert all(row["status"] != "REJECTED" for row in accesses)
    if not raw_authorized:
        assert any("LOOK_OPERATION_UNAVAILABLE" in str(event["payload"]) for event in trace)
        assert not any(event["kind"] == "evidence_window_delivered" for event in trace)



@pytest.mark.parametrize("raw_authorized", [False, True])
def test_gda_final_restore_still_requires_host_authorization(raw_authorized):
    from anthill.diagnosis.general_diagnosis.native_tools import diagnosis_native_tools

    payload = {
        "context_pack": {"evidence_access_options": {"raw_text_authorized": raw_authorized}},
        "final_turn": True,
    }

    def menu(**overrides):
        return {
            tool["function"]["name"]: tool["function"]
            for tool in diagnosis_native_tools({**payload, **overrides})
        }

    assert set(menu()) == {"respond"}
    offered = menu(settlement_restore_available=True)
    if raw_authorized:
        assert set(offered) == {"respond", "look"}
        restore = offered["look"]["parameters"]["properties"]["request"]
        assert restore["properties"]["operation"]["const"] == "restore"
        assert restore["properties"]["stream"] == {"type": "string", "const": "stdout"}
    else:
        assert set(offered) == {"respond"}



@pytest.mark.parametrize(
    "evidence",
    [
        [],
        [{"active": True, "epoch_match": "MATCH", "fact": {"kind": "raw_cli"}}],
        [{"active": True, "epoch_match": "MISMATCH", "fact": {"kind": FACT}}],
        [{"active": False, "epoch_match": "MATCH", "fact": {"kind": FACT}}],
    ],
    ids=["no-fact", "raw-locator", "stale-fact", "inactive-fact"],
)
def test_gda_recovery_does_not_ask_for_hypothesis_without_current_fact(evidence):
    from anthill.diagnosis.agents.structured import ModelDelivery
    from anthill.diagnosis.general_diagnosis.supervisor import _expose_native_actions

    current = {
        "context_pack": {
            "action_availability": {"verify": {"available": False}},
            "evidence_access_options": {"recall": True, "raw_text_authorized": False},
            "evidence_summary": evidence,
        },
        "committed_hypothesis_refs": [],
        "final_turn": False,
    }
    tools = []
    _expose_native_actions(
        current,
        ModelDelivery("diagnosis.general", "diagnosis:fixture", lambda *_: None),
        tools,
        replanning_paths={"hypothesize": "Register a hypothesis if there is evidence."},
        settle_delivery=False,
    )
    assert "No current hypothesis is registered" not in current["required_next_action"]
    assert {"look", "hypothesize", "respond"} <= set(current["available_tools"])

