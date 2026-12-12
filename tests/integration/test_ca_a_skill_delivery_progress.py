"""Isolate Skill load, delivery, and network progress in the Scoping SDK loop."""

import json

import pytest
import test_runtime_p01 as runtime
from test_r1_multihop_integration import SEED, TRANSIT, _checked_wire, _environment, _observe

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.network import READ_CLI
from anthill.diagnosis.agents.structured import model_delivery
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel

SKILL = "diagnostic.l3_reachability"
OTHER = ("diagnostic.arp_nd", "diagnostic.interface_address")
QUERY = ("explore", {"mode": "FIND_ADDRESS", "address": "192.0.2.1"})
HANDOFF = ("handoff", {
    "handoff_readiness": "PARTIAL",
    "unresolved_premises": [{
        "premise": "The gateway owner remains unknown.",
        "impact_on_diagnosis": "A local interface address does not identify the gateway.",
    }],
})


def load(skill=SKILL):
    return "learn", {"skill_id": skill}


@pytest.mark.parametrize(
    "branch", ["structure", "repeat", "catalog-omitted", "distinct", "last-call"],
)
async def test_scoping_skill_delivery_and_progress(branch, tmp_path, monkeypatch):
    peer = TRANSIT[0]
    env = _environment({SEED: "Interface eth0 reports 198.51.100.2/24.\n", peer: "Unused.\n"})
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: env)
    if branch == "catalog-omitted":
        propose = OpenAIStructuredModel._propose_once

        async def force_capacity(self, *args, **kwargs):
            delivery = model_delivery.get()
            if delivery is None:
                return await propose(self, *args, **kwargs)
            prepare = delivery.prepare

            def compact(wire, fits):
                def fits_without_body(candidate):
                    pack = json.loads(candidate[-1]["content"])["context_pack"]
                    return not pack.get("knowledge_slices") and fits(candidate)

                return prepare(wire, fits_without_body)

            delivery.prepare = compact
            try:
                return await propose(self, *args, **kwargs)
            finally:
                delivery.prepare = prepare

        monkeypatch.setattr(OpenAIStructuredModel, "_propose_once", force_capacity)

    scripts = {
        "structure": [load(), None, HANDOFF],
        "repeat": [load(), load(), load(), load(), load(), HANDOFF],
        "catalog-omitted": [("learn", {"query": "reachability"}), load(), QUERY, HANDOFF],
        "distinct": [load(), *(load(skill) for skill in OTHER), QUERY, QUERY, QUERY, QUERY, HANDOFF],
        "last-call": [load(), HANDOFF],
    }
    sent = []

    def provider(_, payload):
        sent.append(payload)
        turn = len(sent)
        if turn == 1:
            return runtime.tools_reply(*_observe(SEED))
        response = scripts[branch][turn - 2]
        if response is None:
            [window] = material_ranges(payload)
            assert payload["context_pack"]["knowledge_slices"][0]["skill_id"] == SKILL
            assert "final_instruction" not in payload
            return runtime.tools_reply("structure_update", {"assertions": [{
                "subject": f"{SEED} interface eth0",
                "basis_refs": [window["source_ref"]],
            }]})
        return runtime.tools_reply(*response)

    mock, errors = _checked_wire(provider, tmp_path)
    result, _ = await runtime.run_case(
        tmp_path, monkeypatch, mock, operations={READ_CLI}, devices=(SEED, peer),
        scoping_limits=ScopingLimits(max_calls=3 if branch == "last-call" else 10, case_reserve=()),
        scoping_only=True,
    )
    if errors:
        raise errors[0]
    assert len(sent) == 1 + len(scripts[branch])
    loads = runtime.events(result, "skill_loaded")
    delivered = runtime.events(result, "scoping_knowledge_delivered")
    progress = [row for row in runtime.events(result, "scoping_turn") if "progress_effect" in row]
    [handoff] = runtime.events(result, "scoping_result")
    assert handoff["physical_reads"] == 1
    pack = sent[-1]["context_pack"]
    if branch == "catalog-omitted":
        [catalog] = runtime.events(result, "skill_discovered")
        assert catalog["matches"] > 0
        assert {row["status"] for row in loads} == {"LOADED"}
        assert not any(item["context_pack"].get("knowledge_slices") for item in sent)
        assert not delivered
        assert all("DELIVERED_SKILL" not in row["progress_basis"] for row in progress)
    elif branch == "structure":
        assert len(delivered) == 1 and handoff["handoff_mode"] == "AUTONOMOUS_RETURN"
        assert progress[-1]["progress_effect"] == "RESET"
        assert {"DELIVERED_SKILL", "COMMITTED_TOPOLOGY"} <= set(progress[-1]["progress_basis"])
    elif branch == "last-call":
        assert len(delivered) == 1 and pack["knowledge_slices"][0]["skill_id"] == SKILL
        assert handoff["return_trigger"] == "MODEL_BUDGET" and handoff["model_calls"] == 3
    else:
        assert progress[-1]["progress_effect"] == progress[-2]["progress_effect"] == "INCREMENT"
        assert handoff["return_trigger"] == "NO_PROGRESS"
        if branch == "repeat":
            assert len(delivered) == 1
            assert [row["status"] for row in loads] == ["LOADED", "REUSED", "REUSED", "REUSED", "REUSED"]
        else:
            assert len(delivered) == 3
            assert sum(row["progress_basis"] == ["DELIVERED_SKILL"] for row in progress) == 3


@pytest.mark.asyncio
async def test_repeated_invalid_discovery_leaves_reads_and_handoff_available(tmp_path, monkeypatch):
    from test_r1_multihop_integration import CAPTURES

    peer = TRANSIT[0]
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: _environment({
        SEED: CAPTURES[SEED], peer: CAPTURES[peer],
    }))
    steps = []

    def provider(messages, payload):
        steps.append(payload)
        if len(steps) == 1:
            return runtime.tools_reply(*_observe(SEED))
        if len(steps) in (2, 3, 4):
            return runtime.tools_reply("structure_update", {"assertions": [
                {"subject": {"device": SEED}, "basis_refs": ["span:missing"], "reason": f"Attempt {len(steps)}"},
            ]})
        if len(steps) == 5:
            return runtime.tools_reply(*_observe(peer))
        return runtime.tools_reply(*HANDOFF)

    mock, errors = _checked_wire(provider, tmp_path)
    result, _ = await runtime.run_case(
        tmp_path, monkeypatch, mock, operations={READ_CLI}, devices=(SEED, peer),
        scoping_limits=ScopingLimits(max_calls=9, case_reserve=()), scoping_only=True,
    )
    if errors:
        raise errors[0]
    def menu(turn):
        wire = json.loads((tmp_path / f"sdk-{turn:02d}.json").read_text())
        return {tool["function"]["name"] for tool in wire["tools"]}
    assert "Repeated structure" in steps[4]["investigation_feedback"]
    assert "structure_update" not in menu(5)
    assert {"observe", "handoff"} <= menu(5)
    assert "structure_update" in menu(6)
    [summary] = runtime.events(result, "scoping_result")
    assert summary["handoff_mode"] == "AUTONOMOUS_RETURN"
