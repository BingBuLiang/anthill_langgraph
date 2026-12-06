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
                "objective": "Investigate the local structure at the affected interface.",
                "known_objects": [{"object_type": "DEVICE", "identity": {"device": DEVICES[0]}}],
                "structural_unknowns": ["Which interface is attached?"], "boundary_devices": [DEVICES[0]],
                "expected_result": "Report the observed neighborhood and any open issues.",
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


async def test_initial_sdk_and_host_exclude_both_legacy_writes(tmp_path, monkeypatch):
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
            assert tools == {"read_cli", "inspect_evidence", "query_topology", "load_skill",
                             "submit_topology_update", "return_result"}
        if rounds <= len(attempted):
            return tools_reply(*attempted[rounds - 1])
        return tools_reply("return_result", {"sufficiency": "PARTIAL"})

    result, store = await exercise(tmp_path, monkeypatch, provider)
    assert rounds == 2 and not physical
    rejected = [row for row in events(result, "scoping_tool_result") if row["status"] == "REJECTED"]
    assert [row["code"] for row in rejected] == ["TOOL_NOT_EXPOSED", "TOOL_NOT_EXPOSED"]
    assert not events(result, "scoping_topology_committed")
    with store.transaction(write=False) as tx:
        assert not tx.context(result.case_id).leads and not tx.context(result.case_id).open_needs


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
        return tools_reply("return_result", {"summary": "The local peer enumeration reports zero peers.",
                                            "sufficiency": "SUFFICIENT"})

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
        assert handoff.outcome == "PARTIAL" and handoff.agent_sufficiency == "SUFFICIENT"
        assert handoff.evidence_refs and not handoff.topology_refs and not handoff.lead_refs
        assert not tx.topology(result.case_id).nodes and not tx.context(result.case_id).open_needs


@pytest.mark.parametrize("illegal_final", [False, True])
async def test_unknown_progress_bounded_history_skill_and_return_only(tmp_path, monkeypatch, illegal_final):
    physical = replay(monkeypatch)
    requests = []

    def provider(request):
        wire = json.loads(request.content)
        payload = view(request)
        if payload is None:
            return _interpret()
        requests.append(wire)
        round_no = len(requests)
        tools = {entry["function"]["name"]: entry["function"]["parameters"] for entry in wire["tools"]}
        pack = payload["context_pack"]
        if round_no < 6:
            assert {"record_lead", "record_unknown", "submit_topology_update", "return_result"} <= tools.keys()
            assert "leads" not in tools["submit_topology_update"]["properties"]
            lead = tools["record_lead"]
            definition = lead["properties"]["basis_refs"]["$ref"].rsplit("/", 1)[-1]
            assert lead["$defs"][definition]["minItems"] == 1
        if round_no == 1:
            return tools_reply("load_skill", {"skill_id": "diagnostic.vrrp"})
        [skill] = pack["knowledge_slices"]
        assert skill["skill_id"] == "diagnostic.vrrp" and skill["content"]
        assert skill["content"] not in pack["skill_feedback"]["message"]
        if round_no == 2:
            return tools_reply("record_unknown", _unknown("Which physical interface connects the peers?"))
        if round_no == 3:
            return tools_reply("record_unknown", _unknown("Which other cable is part of the observed path?"))
        if round_no in {4, 5}:
            if round_no == 4:
                assert payload["earlier_actions"] == [
                    {"tool": "record_unknown", "status": "COMMITTED", "knowledge_committed": True},
                ]
            return tools_reply("record_unknown", _unknown("  WHICH OTHER CABLE IS PART OF THE OBSERVED PATH?  "))
        assert round_no == 6 and tools.keys() == {"return_result"}
        assert payload["earlier_actions"] == [
            {"tool": "record_unknown", "status": "NO_CHANGE", "knowledge_committed": False},
        ]
        assert len([message for message in wire["messages"] if message["role"] == "assistant"]) == 1
        assert not payload.get("evidence_working_set")
        if illegal_final:
            return tools_reply("record_unknown", _unknown("This terminal write must never execute."))
        return tools_reply("return_result", {"sufficiency": "PARTIAL", "unresolved": ["Actual interconnect"]})

    result, store = await exercise_delegated(tmp_path, monkeypatch, provider, max_calls=8)
    assert len(requests) == 6 and not physical
    [delivery] = events(result, "scoping_knowledge_delivered")
    assert delivery["invocation"].endswith(":2")
    progress = {row["round"]: row["progress"] for row in events(result, "scoping_turn") if "no_progress" in row}
    assert [progress[i] for i in (2, 3, 4, 5)] == [True, True, False, False]
    [closing] = events(result, "scoping_return_only_dispatched")
    assert closing["round"] == 6 and closing["trigger"] == "NO_PROGRESS"
    [returned] = [row for row in events(result, "scoping_result") if row.get("parent_action_id")]
    assert returned["handoff_mode"] == ("HOST_FORCED_STOP" if illegal_final else "HOST_ASSISTED_RETURN")
    assert returned["stop_reason"] == ("SCOPING_NO_PROGRESS" if illegal_final else "RETURN_RESULT_ASSISTED")
    if illegal_final:
        assert "SCOPING_RETURN_ONLY" in str(events(result, "scoping_turn"))
        assert returned["agent_sufficiency"] is None
    assert len(returned["unresolved_need_refs"]) == 2
    with store.transaction(write=False) as tx:
        assert len(tx.context(result.case_id).open_needs) == 2
    (tmp_path / "e5-sdk-context-examples.json").write_text(json.dumps({
        "normal_tools": requests[0]["tools"],
        "recent_history_and_skill": requests[3]["messages"],
        "return_only": requests[-1],
    }, ensure_ascii=False, indent=2))


async def test_write_limit_and_rejection_feedback_leave_committed_need_intact(tmp_path, monkeypatch):
    replay(monkeypatch)
    rounds = 0

    def provider(request):
        nonlocal rounds
        payload = view(request)
        if payload is None:
            return _interpret()
        rounds += 1
        if rounds == 1:
            return tools_reply("record_unknown", _unknown("Which link is physically present?"))
        if rounds == 2:
            return tools_reply("record_lead", {"statement": "Unconfirmed lead.", "basis_refs": ["ev:missing"]},
                               ("record_unknown", _unknown("No second write may execute.")))
        if rounds == 3:
            assert payload["protocol_feedback"]["code"] == "SCOPING_BATCH_CONFLICT"
            assert payload["protocol_feedback"]["knowledge_committed"] is False
            return tools_reply("record_lead", {"statement": "Another proposal.", "basis_refs": ["ev:missing"]})
        tool_result, = [json.loads(row["content"]) for row in json.loads(request.content)["messages"]
                        if row["role"] == "tool"]
        assert tool_result["knowledge_committed"] is False
        assert tool_result["feedback"]["field_path"] == "basis_refs[0]"
        return tools_reply("return_result", {"sufficiency": "PARTIAL"})

    result, store = await exercise_delegated(tmp_path, monkeypatch, provider)
    [handoff] = [row for row in events(result, "scoping_result") if row.get("parent_action_id")]
    assert handoff["handoff_mode"] == "HOST_ASSISTED_RETURN"
    with store.transaction(write=False) as tx:
        context = tx.context(result.case_id)
        assert len(context.open_needs) == 1 and not context.leads
