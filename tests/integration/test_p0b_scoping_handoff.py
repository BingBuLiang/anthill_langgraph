"""Controlled Scoping-to-diagnosis handoff and actor-specific raw evidence checks."""

from native_tool_fixture import scoping_handoff
from test_initial_scoping_handoff import BGP_READ, CLI, EMPTY_TURN, RAW, Model, run
from test_p4_a_2_vertical_slices import event_rows

from gda_fixtures import material_index

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.orchestration.dynamic_scoping import ScopingLimits



async def test_handoff_carries_canonical_node_references(tmp_path, monkeypatch, fake_docker):
    def finish(payload):
        [evidence] = payload["context_pack"]["evidence_summary"]
        return {
            "structure_update": {"assertions": [{
                "kind": "object", "subject": {"device": "CE", "type": "device"},
                "attributes": {"protocol": "BGP"}, "basis_refs": [evidence["evidence_id"]],
                "reason": "The cited local BGP observation identifies the relevant protocol.",
            }]},
            "handoff": scoping_handoff(
                ("Peer identity", "The peer's remote role is unconfirmed."),
                statements=(("A peer lead was observed.", (evidence["evidence_id"],)),),
            ),
        }

    model = Model([{"read_network": BGP_READ}, finish])
    _, store, result = await run(tmp_path, monkeypatch, fake_docker, model)
    pack = model.first_gda["context_pack"]
    scoping = pack["scoping_result"]
    [node] = [row for row in pack["topology"]["nodes"] if row["object"]["object_type"] == "DEVICE"]
    assert node["id"] in scoping["topology_refs"]
    assert node["attributes"] == {"open:protocol": "BGP"}
    assert not {"relations", "discovered_objects", "suggested_next_steps"} & scoping.keys()
    handoff = pack["initial_handoff"]
    assert handoff["payload"]["network_context"][0]["statement"] == "A peer lead was observed."
    assert handoff["payload"]["unresolved_premises"][0]["premise"] == "Peer identity"
    with store.transaction(write=False) as tx:
        assert node["id"] in tx.topology(result.case_id).nodes
        [saved] = tx.scoping_results(result.case_id)
        assert saved.communication_ref == handoff["message_id"] and saved.local_payload is None


async def test_scoping_raw_automatically_delivered_before_general_citation(
    tmp_path, monkeypatch, fake_docker,
):
    def scoping_finish(payload):
        assert material_index(payload["context_pack"])
        return {"handoff": scoping_handoff(("Remote side", "The local material does not prove remote adjacency."))}

    def cite_delivered(payload):
        receipt = next(row["source_ref"].removeprefix("receipt:") for row in material_ranges(payload) if row["text"] == RAW)
        return {"propose_hypotheses": [{"mechanism": "Adjacency is incomplete",
            "rationale": "The peer state may explain the symptom.", "fault_targets": ["CE"],
            "basis_refs": ["receipt:" + receipt]}]}

    model = Model([{"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe"}},
                   scoping_finish], [lambda payload: {"propose_hypotheses": {
                       "hypotheses": cite_delivered(payload)["propose_hypotheses"]}},
                       {"action": {"kind": "ABSTAIN", "reason": "Remote side is unknown."}}])
    _, _, result = await run(tmp_path, monkeypatch, fake_docker, model, protocol="ospf")
    assert not event_rows(result, "diagnosis_turn_rejected")
    deliveries = event_rows(result, "evidence_window_delivered")
    child = [row for row in deliveries if row["actor"].startswith("diagnosis.scoping:")]
    general = [row for row in deliveries if row["actor"].startswith("diagnosis.general:")]
    assert child and general and child[0]["receipt_id"] != general[0]["receipt_id"]
    assert len(result.context_pack.epistemic_state.hypotheses) == 1


async def test_handoff_denied_raw_does_not_authorize_evidence_citation(
    tmp_path, monkeypatch, fake_docker,
):
    def finish_scoping(payload):
        assert material_index(payload["context_pack"])
        return {"handoff": scoping_handoff(("Remote side", "The local material does not prove remote adjacency."))}

    def cite_undelivered(payload):
        assert not material_ranges(payload)
        evidence = payload["context_pack"]["scoping_result"]["evidence_refs"][0]
        return {"propose_hypotheses": {"hypotheses": [{"mechanism": "Adjacency is incomplete",
            "rationale": "The peer state may explain the symptom.", "fault_targets": ["CE"],
            "basis_refs": [evidence]}]}}

    def stop(payload):
        assert payload["admission_feedback"]["code"] == "EVIDENCE_NOT_DELIVERED"
        return EMPTY_TURN | {"action": {"kind": "ABSTAIN", "reason": "Raw access denied."}}

    model = Model([{"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe"}},
                   finish_scoping], [cite_undelivered, stop])
    _, _, result = await run(tmp_path, monkeypatch, fake_docker, model,
                             protocol="ospf", raw_allowed=False)
    rejected = event_rows(result, "diagnosis_turn_rejected")
    assert len(rejected) == 1 and "EVIDENCE_NOT_DELIVERED" in rejected[0]["reason"]
    assert not event_rows(result, "evidence_window_delivered")
