"""C5 regressions on actual SDK requests, Host delivery and SQLite commits."""

import json

from test_runtime_p01 import SCOPING, events, run_case, completion, tools_reply

from anthill.case.orchestration.cognition import cognition_view
from anthill.case.orchestration.epistemic_state import EpistemicState
from anthill.contracts.cognition import (
    BoundRef, Claim, ClaimEvaluation, CognitionCommit, Hypothesis, Producer, Relation,
)
from anthill.contracts.enums import BudgetResource, CaseStatus


def test_projection_retains_older_counterevidence_and_independent_disagreement():
    state = EpistemicState(case_id="case:projection")
    gda = Producer(role="diagnosis.general")
    hva = Producer(role="diagnosis.verifier", assignment_ref="assignment:review")
    h = BoundRef(ref="hyp:target", version=1)
    c = BoundRef(ref="claim:disputed", version=1)
    source = BoundRef(ref="evidence:counter", version="capture-v1")
    newer_claims = tuple(
        Claim(ref=f"claim:other-{i}", statement=f"Unrelated claim {i}", version=1, producer=gda)
        for i in range(26)
    )
    recent_supports = tuple(
        Relation(source=BoundRef(ref=f"evidence:{i}", version="capture-v1"),
                 target=h, relation="SUPPORTS", producer=gda)
        for i in range(50)
    )
    base = dict(case_id=state.case_id, invocation="test", request_digest="test")
    state.record_cognition(CognitionCommit(
        **base, tool_call_id="gda", revision=1, producer=gda,
        hypotheses=(Hypothesis(ref=h.ref, mechanism="Possible mechanism", rationale="Investigate"),),
        claims=(Claim(ref=c.ref, statement="Disputed condition", version=1, producer=gda), *newer_claims),
        evaluations=(ClaimEvaluation(subject=c, status="PROVISIONAL", basis=(source,), producer=gda),),
        relations=(Relation(source=source, target=h, relation="REFUTES", producer=gda), *recent_supports),
    ))
    state.record_cognition(CognitionCommit(
        **base, tool_call_id="hva", revision=2, producer=hva,
        evaluations=(ClaimEvaluation(subject=c, status="REFUTED", basis=(source,), producer=hva),),
    ))

    def material(_ref, _field):
        return "capture-v1"

    overview = cognition_view(state, material)
    claims = [row for row in overview["nodes"] if row["kind"] == "claim"]
    assert len(claims) == 24
    [disputed] = [row for row in claims if row["ref"] == c.ref]
    assert {row["status"] for row in disputed["evaluations"]} == {"PROVISIONAL", "REFUTED"}
    for view in (overview, cognition_view(state, material, focus_refs=(h.ref,), bounded=False)):
        assert len(view["relations"]) == 48
        assert view["relations"][0]["relation"] == "REFUTES"
        assert view["relations"][0]["source"]["ref"] == source.ref
    assert len(cognition_view(state, material, bounded=False)["relations"]) == 51


async def test_unrelated_query_preserves_reference_failure_and_explicit_reread_is_charged(
    tmp_path, monkeypatch,
):
    turns = []
    refs = {}

    def inspect():
        return tools_reply("inspect_evidence", {"request": {
            "operation": "read", "observation_ids": [refs["observation"]],
            "stream": "stdout", "byte_range": [0, 24],
        }})

    def claim(basis):
        return tools_reply("submit_claims", {"claims": [{
            "ref": "local:c", "statement": "The source has relevant local configuration.",
            "status": "SUPPORTED", "rationale": "Check the delivered configuration excerpt.",
            "basis_refs": [basis],
        }]})

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        turns.append(payload)
        match len(turns):
            case 1:
                return tools_reply("read_network", {
                    "device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"},
                    "purpose": "Collect local configuration.",
                })
            case 2:
                [raw] = [row for row in payload["context_pack"]["evidence_catalog"]
                         if row["content_kind"] == "RAW_CAPTURE"]
                refs.update(evidence=raw["evidence_id"], observation=raw["observation_id"])
                return claim(refs["evidence"])
            case 3:
                issue = payload["admission_feedback"]
                assert issue["code"] == "EVIDENCE_NOT_DELIVERED"
                assert issue["field_path"] == "claims[0].basis_refs[0]"
                assert "look" in issue["next_step"] and not issue["committed"]
                return tools_reply("query_topology", {"mode": "LIST_DEVICES"})
            case 4:
                return claim(refs["evidence"])
            case 5:
                assert payload["admission_correction"]["same_reference_attempts"] == 2
                assert payload["admission_feedback"]["code"] == "EVIDENCE_NOT_DELIVERED"
                assert not payload.get("final_turn")
                return inspect()
            case 6:
                [window] = payload["evidence_working_set"]
                refs["receipt"] = window["receipt_id"]
                return claim("receipt:" + refs["receipt"])
            case 7:
                assert not payload.get("evidence_working_set")
                assert "receipt:" + refs["receipt"] in json.dumps(payload["context_pack"]["cognition_graph"])
                return inspect()
            case 8:
                [window] = payload["evidence_working_set"]
                assert window["receipt_id"] == refs["receipt"]
                return tools_reply("abstain", {"reason": "Local configuration alone leaves a causal gap."})
        raise AssertionError("Unexpected model call")

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert len(turns) == 8
    assert len(events(result, "cognition_committed")) == 1
    [first, repeated] = events(result, "evidence_working_set_dispatched")
    assert [first["raw_bytes"], repeated["raw_bytes"]] == [24, 24]
    assert [first["reprojected_bytes"], repeated["reprojected_bytes"]] == [0, 24]
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.MODEL_RAW_BYTES] == 48
        assert len(tx.observations(result.case_id)) == 1


async def test_delivered_premise_report_is_indexed_and_restorable_to_gda(tmp_path, monkeypatch):
    general = 0
    report_ref = None

    def provider(request):
        nonlocal general, report_ref
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            return tools_reply("report", {
                "status": "UNDETERMINED", "rationale": "Premise remains open.",
                "unresolved": ["Need another sample."],
            })
        general += 1
        if general == 1:
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": "The route is missing.", "rationale": "Check the current route.",
                "fault_targets": ["CE"],
            }]})
        if general == 2:
            return tools_reply("verify_open", {
                "goal": {"mode": "premise", "question": "Does the route match?",
                         "related_hypotheses": payload["committed_hypothesis_refs"]},
                "targets": [{"device": "CE"}],
            })
        if general == 3:
            report = payload["feedback"]
            report_ref = report["report_ref"]
            assert report["rationale"] == "Premise remains open."
            return tools_reply("query_topology", {"mode": "LIST_DEVICES"})
        if general == 4:
            [index] = payload["context_pack"]["verification_reports"]
            assert index["report_ref"] == report_ref and index["indexed"]
            assert "rationale" not in index
            return tools_reply("inspect_evidence", {
                "request": {"operation": "get_cognition_graph", "refs": [report_ref]},
            })
        if general == 5:
            [restored] = payload["context_pack"]["evidence_access_feedback"]["verification_reports"]
            assert restored["report_ref"] == report_ref and restored["applicable"]
            assert restored["rationale"] == "Premise remains open."
            assert restored["unresolved"] == ["Need another sample."]
            return tools_reply("abstain", {"reason": "The investigation did not establish the mechanism."})
        raise AssertionError("Unexpected model call")

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED and general == 5, result.rendered_answer
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(result.case_id)
    [delivery] = [row for row in journal if row["kind"] == "verification_report_delivered"]
    assert delivery["payload"]["report_ref"] == report_ref
