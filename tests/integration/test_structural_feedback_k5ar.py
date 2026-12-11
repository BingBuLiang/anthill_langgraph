"""R1/R3 use real native SDK HTTP with an already-authorized static capture."""

from native_tool_fixture import scoping_handoff
import json

import pytest
import test_runtime_p01 as runtime

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.network import READ_CLI
from anthill.ctbench.session import CTBenchEnvironment
from gda_fixtures import sdk_feedback
from test_structural_assertions_k4 import (
    CORE,
    CORE_RIB,
    QUOTAS,
    RIB,
    ReplayOnly,
    ScriptedProvider,
    assert_committed_reads,
    collect_windows,
    observe,
    receipt,
)


async def test_actual_native_validation_feedback_and_parser_reuse(tmp_path, monkeypatch):
    replay = ReplayOnly(question=1, devices=("Core_SW_01",), envelopes={(CORE, RIB): CORE_RIB.body()})
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: CTBenchEnvironment(replay, 1, {CORE: (RIB,)}))
    privately_supplied_key = "private-K5_R1/interface.10.0.0.0"
    received = {}
    update_ref = None
    parser_feedback = None
    actual_mixed = None

    def oversized(valid, count):
        return "structure_update", {"assertions": [valid] * count}

    def reply(role, turn, wire):
        nonlocal update_ref, parser_feedback, actual_mixed
        assert role == "scoping"
        collect_windows(wire, received)
        current = sdk_feedback(wire["messages"])
        call_id = f"k4-scoping-{turn - 1}-"
        if turn == 1:
            return [observe(CORE, RIB)]
        valid = {
            "kind": "attribute",
            "subject": {"device": CORE, "type": "interface", "name": "Vlanif202"},
            "attributes": {"reported_route": {
                "prefix": "0.0.0.0/0", "next_hop": "10.1.200.5", "interface": "Vlanif202",
            }},
            "basis_refs": [receipt(received, CORE, RIB)],
        }
        if turn == 2:
            parser_feedback = current[f"{call_id}0"]["committed_parser_updates"]
            edges = parser_feedback["edges"]
            assert 0 < len(edges["examples"]) <= 4
            assert all(set(row) == {"id", "category", "fields"} for row in edges["examples"])
            sample = next(row for row in edges["examples"] if row["category"] == "ROUTE_NEXT_HOP")
            update_ref = sample["id"]
            assert edges["query"] == {
                "tool": "explore", "mode": "GET_RELATION_DETAIL", "ref_field": "relation_ref",
            }
            assert all(secret not in json.dumps(edges) for secret in (
                "10.1.200.5", "cli-topology-v1:", "producer", "locators",
            ))
            return [oversized(valid, 6), ("explore", {
                "mode": "GET_RELATION_DETAIL", "relation_ref": update_ref,
            })]
        if turn in {3, 4, 5}:
            result = current[f"{call_id}0"]
            count = {3: 6, 4: 7, 5: 0}[turn]
            assert result["status"] == "REJECTED" and result["code"] == "INVALID_TOOL_ARGUMENTS"
            assert result["executed"] is False and result["assertions_executed"] == 0
            assert (result["assertions_supplied"], result["min_assertions"], result["max_assertions"]) == (
                count, 1, 4,
            )
            [issue] = result["detail"]
            assert issue["field_path"] == "assertions"
            assert issue["constraint"] == ("max_length=4" if count else "min_length=1")
            if turn == 3:
                asked = current[f"{call_id}1"]["evidence_access_feedback"]
                assert asked["status"] == "OK" and [row["id"] for row in asked["edges"]] == [update_ref]
                return [oversized(valid, 7)]
            if turn == 4:
                return [oversized(valid, 0)]
            actual_mixed = [valid, {**valid, "attributes": {privately_supplied_key: "opaque-value"}}]
            return [("structure_update", {"assertions": actual_mixed})]
        assert turn == 6
        result = current[f"{call_id}0"]
        assert result["status"] == "PARTIAL"
        require, invalid = result["results"]
        assert require["index"] == 0 and require["outcome"] == "ALREADY_EXISTS"
        assert require["assurance"] == "DETERMINISTIC"
        assert invalid["index"] == 1 and invalid["outcome"] == "INVALID_ARGUMENTS"
        assert invalid["field_path"] == "assertions[1].attributes.<key>"
        assert "1–64 characters" in invalid["detail"] and "attribute value, not in a key" in invalid["detail"]
        assert privately_supplied_key not in json.dumps(result) and "opaque-value" not in json.dumps(result)
        previous = {
            msg["tool_call_id"]: json.loads(msg["content"])
            for msg in wire["messages"] if msg["role"] == "tool"
        }
        assert previous["k4-scoping-1-0"]["committed_parser_updates"] == parser_feedback
        assert previous["k4-scoping-2-0"]["assertions_supplied"] == 6
        [mixed] = wire["messages"][-3]["tool_calls"]
        assert json.loads(mixed["function"]["arguments"]) == {"assertions": actual_mixed}
        return [("handoff", scoping_handoff(("Parser reports do not prove forwarding.", "A local report does not observe forwarding.")))]

    provider = ScriptedProvider(reply)
    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, devices=(CORE,), operations={READ_CLI}, scoping_only=True,
        scoping_limits=ScopingLimits(max_calls=8, max_reads=8, case_reserve=()), quotas=QUOTAS,
        question=f"Inspect available routing information on {CORE}.",
    )
    provider.require_transport_evidence(result)
    assert provider.turns["scoping"] == 6 and replay.calls == [(CORE, RIB)]
    assert_committed_reads(result, store, replay)
    outcomes = runtime.events(result, "scoping_interaction_structure_item_outcome")
    assert [(row["tool_call_id"], row["item_index"]) for row in outcomes] == [
        ("k4-scoping-5-0", 0), ("k4-scoping-5-0", 1),
    ]
    assert privately_supplied_key not in json.dumps(result.diagnosis_trace)
    with store.transaction(write=False) as tx:
        edge = tx.topology(result.case_id).edges[update_ref]
        assert edge.relation_type == "ROUTE_NEXT_HOP"
        assert not runtime.events(result, "scoping_structural_assertion_committed")


@pytest.mark.parametrize(
    ("payload", "record_status"),
    (
        ('{"assertions":[malformed-private-value]', "UNSAFE_ARGUMENT_ENCODING"),
        ('{"assertions":["' + "x" * 66_000 + '"]}', "RECORD_LIMIT"),
    ),
    ids=("malformed", "over-bytes"),
)
async def test_c0_unsafe_assistant_stop_still_precedes_validation(tmp_path, monkeypatch, payload, record_status):
    replay = ReplayOnly(question=1, devices=("Core_SW_01",), envelopes={(CORE, RIB): CORE_RIB.body()})
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: CTBenchEnvironment(replay, 1, {CORE: (RIB,)}))

    def reply(role, turn, wire):
        assert role == "scoping" and turn == 1
        return [("structure_update", {"assertions": []}), observe(CORE, RIB)]

    class RawScript(ScriptedProvider):
        def __call__(self, request):
            response = super().__call__(request)
            if self.attempts[-1][0] == "scoping" and self.turns["scoping"] == 1:
                calls = response.json()["choices"][0]["message"]["tool_calls"]
                calls[0]["function"]["arguments"] = payload
                return runtime.completion(calls=calls)
            return response

    provider = RawScript(reply)
    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, devices=(CORE,), operations={READ_CLI}, scoping_only=True,
        scoping_limits=ScopingLimits(max_calls=4, max_reads=8, case_reserve=()), quotas=QUOTAS,
    )
    provider.require_transport_evidence(result)
    assert provider.turns["scoping"] == 1 and replay.calls == []
    [archive] = runtime.events(result, "scoping_interaction_assistant_received")
    assert archive["record"] == {"status": record_status}
    [stopped] = runtime.events(result, "scoping_interaction_stopped")
    assert stopped["code"] == "SCOPING_INTERACTION_RECORD_FAILED"
    assert not runtime.events(result, "scoping_interaction_structure_item_outcome")
    assert "malformed-private-value" not in json.dumps(result.diagnosis_trace)
    with store.transaction(write=False) as tx:
        assert not tx.observations(result.case_id)


async def test_run01_parser_vrrp_metadata_has_a_queryable_current_relation(tmp_path, monkeypatch):
    from test_k5_a_r_handoff import VRRP, exact_run01_captures

    row = (CORE, VRRP)
    replay = ReplayOnly(question=1, devices=("Core_SW_01",), envelopes={row: exact_run01_captures()[row]})
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: CTBenchEnvironment(replay, 1, {CORE: (VRRP,)}))
    edge_ref = None

    def reply(role, turn, wire):
        nonlocal edge_ref
        assert role == "scoping"
        if turn == 1:
            return [observe(*row)]
        [result] = sdk_feedback(wire["messages"]).values()
        if turn == 2:
            metadata = result["committed_parser_updates"]
            instance = next(item for item in metadata["nodes"]["examples"] if item["category"] == "VRRP_INSTANCE")
            assert "state" in instance["fields"] and "virtual_ip" in instance["fields"]
            [first, *_] = metadata["edges"]["examples"]
            assert first["category"] == "VRRP_INSTANCE_ON_INTERFACE"
            edge_ref = first["id"]
            selector = metadata["edges"]["query"]
            assert selector == {"tool": "explore", "mode": "GET_RELATION_DETAIL", "ref_field": "relation_ref"}
            assert "cli-topology-v1:" not in json.dumps(metadata)
            return [(selector["tool"], {"mode": selector["mode"], selector["ref_field"]: edge_ref})]
        assert turn == 3
        query = result["evidence_access_feedback"]
        [edge] = query["edges"]
        assert query["status"] == "OK" and edge["id"] == edge_ref
        assert edge["relation_type"] == "VRRP_INSTANCE_ON_INTERFACE"
        return [("handoff", scoping_handoff(("No forwarding proof.", "The reported route only identifies a candidate.")))]

    provider = ScriptedProvider(reply)
    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, devices=(CORE,), operations={READ_CLI}, scoping_only=True,
        scoping_limits=ScopingLimits(max_calls=4, max_reads=8, case_reserve=()), quotas=QUOTAS,
        question=f"Inspect VRRP instances on {CORE}.",
    )
    provider.require_transport_evidence(result)
    assert provider.turns["scoping"] == 3 and replay.calls == [row]
    assert_committed_reads(result, store, replay)
