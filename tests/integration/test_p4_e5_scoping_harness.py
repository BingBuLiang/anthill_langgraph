"""E5 wire contracts through the production Scoping SDK, Host and SQLite."""
import json

import pytest

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.network import READ_CLI
from test_p4_e4_knowledge_handoff import DEVICES, exercise, replay, view
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply


def _interpret():
    return completion(content={
        "goal": {"symptoms": [{"symptom_id": "s1", "description": "VRRP dual-master on Vlanif120.",
                               "object_hints": list(DEVICES)}]},
        "seed_hints": list(DEVICES),
    })


def _unknown(question):
    return {"kind": "PHYSICAL_ADJACENCY", "question": question}


async def exercise_delegated(tmp_path, monkeypatch, provider, *, max_calls=7):
    requested = False
    failures = []

    def guarded(request):
        nonlocal requested
        wire = json.loads(request.content)
        if "tools" in wire and not wire["messages"][0]["content"].startswith("# Scoping Agent"):
            if requested:
                return tools_reply("abstain", {"reason": "The requested structure remains open."})
            requested = True
            return tools_reply("delegate_scoping", {"goal": {
                "question": "Which interface is attached?",
                "purpose": "Report the observed neighborhood and any open issues.",
                "focus_devices": [DEVICES[0]],
            }})
        try:
            return provider(request)
        except Exception as exc:
            failures.append(exc)
            raise

    result = await run_case(
        tmp_path, monkeypatch, guarded, devices=DEVICES, operations={READ_CLI},
        delegated_scoping_limits=ScopingLimits(max_calls=max_calls, case_reserve=(), parent_reserve=()),
    )
    if failures:
        raise failures[0]
    return result


@pytest.mark.parametrize("delegated", [False, True])
async def test_sdk_and_host_exclude_both_legacy_writes(tmp_path, monkeypatch, delegated):
    physical = replay(monkeypatch)
    attempted = [("record_lead", {"statement": "Check the other side.", "basis_refs": ["ev:fixture"]}),
                 ("record_unknown", _unknown("Which interface is connected?"))]
    rounds = 0

    def provider(request):
        nonlocal rounds
        payload = view(request)
        if payload is None:
            return _interpret()
        rounds += 1
        wire = json.loads(request.content)
        assert not any(name in wire["messages"][0]["content"] for name, _ in attempted)
        tools = {row["function"]["name"] for row in wire["tools"]}
        if rounds == 1:
            assert tools == {"observe", "look", "explore", "learn", "structure_update", "report" if delegated else "handoff"}
        if rounds <= len(attempted):
            return tools_reply(*attempted[rounds - 1])
        return (tools_reply("report", {"answer_status": "UNANSWERED"}) if delegated
                else tools_reply("handoff", {"handoff_readiness": "PARTIAL"}))

    run = exercise_delegated if delegated else exercise
    result, store = await run(tmp_path, monkeypatch, provider)
    assert rounds >= 2 and not physical
    rejected = [row for row in events(result, "scoping_tool_result") if row["status"] == "REJECTED"]
    assert [row["code"] for row in rejected] == ["TOOL_NOT_EXPOSED", "TOOL_NOT_EXPOSED"]
    assert not events(result, "scoping_topology_committed")
    with store.transaction(write=False) as tx:
        assert not tx.topology(result.case_id).nodes


async def test_confirmed_structured_material_alone_supports_partial(tmp_path, monkeypatch):
    rounds = []

    def provider(request):
        payload = view(request)
        if payload is None:
            return completion(content=SCOPING)
        rounds.append(payload)
        if len(rounds) == 1:
            return tools_reply("read_network", {
                "device": "CE", "operation": "READ_BGP_PEER_STATUS", "purpose": "Inspect local peers.",
                "scope": {"vrf": "default", "afi_safi": "ipv4"},
            })
        fact = next(row for row in payload["context_pack"]["evidence_summary"]
                    if row.get("fact", {}).get("peer_count") == 0)
        return tools_reply("handoff", {"handoff_readiness": "SUFFICIENT", "network_context": [{
            "statement": "The local peer enumeration reports zero peers.",
            "epistemic_status": "OBSERVED", "source_refs": [fact["evidence_id"]],
        }]})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, operations={"READ_BGP_PEER_STATUS"}, scoping_only=True,
        bgp_summary={"vrfName": "default", "totalPeers": 0, "displayedPeers": 0, "as": 65000,
                     "routerId": "192.0.2.5", "peers": {}},
        scoping_limits=ScopingLimits(max_calls=3, max_raw_bytes=0, case_reserve=()),
    )
    assert len(rounds) == 2
    assert any(row.get("fact", {}).get("peer_count") == 0 and row.get("active")
               for row in rounds[-1]["context_pack"]["evidence_summary"])
    assert not events(result, "evidence_window_delivered") and not events(result, "scoping_topology_committed")
    with store.transaction(write=False) as tx:
        [handoff] = tx.scoping_results(result.case_id)
        assert handoff.outcome == "PARTIAL" and handoff.local_payload.handoff_readiness == "SUFFICIENT"
        assert handoff.evidence_refs and not handoff.topology_refs
