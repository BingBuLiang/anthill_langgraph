"""Controlled Scoping-to-diagnosis handoff and actor-specific raw evidence checks."""

from test_initial_scoping_handoff import BGP_READ, CLI, EMPTY_TURN, Model, RAW, run
from test_p4_a_2_vertical_slices import event_rows

from anthill.contracts.claims import ObjectRef
import anthill.case.orchestration.diagnosis as diagnosis


async def test_handoff_preserves_bounded_snapshot_objects_without_relations(
    tmp_path, monkeypatch, fake_docker,
):
    original = diagnosis.build_scoping_result
    objects = tuple(ObjectRef.model_validate({
        "object_type": "DEVICE", "identity": {"device": f"LEAD-{i}"},
    }) for i in range(35))

    def result_with_independent_objects(**kwargs):
        result = original(**kwargs)
        return result.model_copy(update={"discovered_objects": objects})

    monkeypatch.setattr(diagnosis, "build_scoping_result", result_with_independent_objects)
    model = Model([{"read_network": BGP_READ}, {"return_result": {
        "summary": "A peer lead was observed.", "unresolved": ["Peer identity"],
        "suggested_next_steps": ["Verify the peer."],
    }}])
    _, _, result = await run(tmp_path, monkeypatch, fake_docker, model)
    scoping = model.first_gda["context_pack"]["scoping_result"]
    assert scoping["discovered_objects"] == [obj.model_dump(mode="json") for obj in objects[:32]]
    assert scoping["omitted_discovered_objects"] == 3
    assert scoping["summary"] == "A peer lead was observed."
    assert scoping["unresolved"] == ["Peer identity"]
    assert scoping["suggested_next_steps"] == ["Verify the peer."]
    assert "references are indexes" in scoping["limitations"][-1]
    assert event_rows(result, "scoping_result")


async def test_scoping_raw_index_rejected_then_general_delivered_span_accepted(
    tmp_path, monkeypatch, fake_docker,
):
    def scoping_finish(payload):
        evidence = payload["context_pack"]["evidence_summary"][0]
        return {"return_result": {"evidence_refs": [evidence["evidence_id"]],
                "summary": "Observed local adjacency.", "unresolved": ["Remote side"]}}

    hypothesis = {"ref": "hyp:ospf", "mechanism": "Adjacency is incomplete",
                  "rationale": "The peer state may explain the symptom."}

    def cite_index(payload):
        pack = payload["context_pack"]
        assert "evidence_access_feedback" not in pack
        evidence = pack["scoping_result"]["evidence_refs"][0]
        return {"hypotheses": [{**hypothesis, "supports": [{
            "meaning": "The adjacency is incomplete.", "basis_ids": [evidence],
        }]}], "critical_unknowns": [],
            "action": {"kind": "ABSTAIN", "reason": "Remote side is unknown."}}

    def inspect(payload):
        assert payload["admission_feedback"]["code"] == "INVALID_HYPOTHESIS_BASIS"
        obs = payload["context_pack"]["scoping_result"]["observation_refs"][0]
        return EMPTY_TURN | {"action": {"kind": "INSPECT_EVIDENCE", "request": {
            "operation": "read", "observation_ids": [obs], "stream": "stdout", "line": 1,
        }}}

    def retain(payload):
        window = payload["context_pack"]["evidence_access_feedback"]["windows"][0]
        assert window["text"] == RAW
        return EMPTY_TURN | {"action": {"kind": "INSPECT_EVIDENCE", "request": {
            "operation": "retain", "receipt_id": window["receipt_id"],
        }}}

    selected_spans = []

    def select(payload):
        span = payload["context_pack"]["evidence_access_feedback"]["span"]["span_id"]
        selected_spans.append(span)
        return EMPTY_TURN | {"action": {"kind": "INSPECT_EVIDENCE", "request": {
            "operation": "selected", "span_id": span,
        }}}

    def cite_delivered(payload):
        feedback = payload["context_pack"]["evidence_access_feedback"]
        assert feedback["windows"][0]["text"] == RAW
        span = selected_spans[0]
        return {"hypotheses": [{**hypothesis, "supports": [{
            "meaning": "The adjacency is incomplete.", "basis_ids": [span],
        }]}], "critical_unknowns": [],
            "action": {"kind": "ABSTAIN", "reason": "Remote side is unknown."}}

    model = Model([{"read_cli": {"device": "CE", "command": CLI, "purpose": "Observe"}},
                   scoping_finish], [cite_index, inspect, retain, select, cite_delivered])
    _, _, result = await run(tmp_path, monkeypatch, fake_docker, model, protocol="ospf")
    rejected = event_rows(result, "diagnosis_turn_rejected")
    assert len(rejected) == 1 and "INVALID_HYPOTHESIS_BASIS" in rejected[0]["reason"]
    deliveries = event_rows(result, "evidence_window_delivered")
    child = [row for row in deliveries if row["actor"].startswith("diagnosis.scoping:")]
    general = [row for row in deliveries if row["actor"].startswith("diagnosis.general:")]
    assert child and general and child[0]["receipt_id"] != general[0]["receipt_id"]
