"""Offline checks through production SDK requests, SQLite, and the CTBench gateway."""

import json
from dataclasses import replace

from native_tool_fixture import stored_material
import pytest

import test_p3_s5_verification as s5_support
from test_p3_s5_verification import claim, claim_rows, events, sdk_role, working_windows

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.contracts.enums import CaseStatus
from anthill.ctbench import CTBenchCase

s5 = s5_support.s5


@pytest.mark.parametrize(("phy", "assessment"), [("up(sd)", "UNDETERMINED"), ("up", "PROVISIONAL")])
async def test_l2_skill_preserves_local_facts_and_delivery_uncertainty(s5, tmp_path, phy, assessment):
    vlan = "display vlan"
    interfaces = "display interface brief"
    device = s5.DEVICE
    local_fact = "The local trunk carries tagged VLAN 30."
    unresolved = "Peer path identity and VRRP advertisement arrival and handling remain unobserved."
    initial = s5.synthetic_fixture("atomic")
    captures = {
        vlan: "VID  Type     Ports\n30   common   TG:Eth-Trunk1(U)\n",
        interfaces: (
            "PHY: Physical; (sd): STP instance discarding\n"
            "Interface                PHY       Protocol\n"
            f"Eth-Trunk1               {phy:<9} up\n"
            "GigabitEthernet0/0/1     down      down\n"
            "GigabitEthernet0/0/2     up        up\n"
        ),
    }
    fixture = replace(
        initial, label="synthetic L2 evidence limits",
        case=CTBenchCase(1, "scenario:s6-l2-synthetic",
                         f"The default gateway 192.0.2.254 is unreachable near {device}. "
                         "Both VRRP peers report Master.\n"
                         + "Route fault" + initial.case.question.partition("Route fault")[2]),
        replies={
            (device, command): json.dumps({
                "status": "success", "device_name": device, "command_executed": command, "result": data,
            }).encode()
            for command, data in captures.items()
        },
        catalog={device: tuple(captures)},
        actions=({"device": device, "command": vlan, "purpose": "Establish local VLAN membership."},),
        candidate={"hypotheses": [{
            "mechanism": "An interruption of advertisement delivery may explain the two local roles.",
            "rationale": "Investigate whether the forwarding path allowed the peers to communicate.",
            "fault_targets": [device],
        }]},
        goal={**initial.goal, "question": "Did these peers receive each other's VRRP advertisements?"},
        handoff={"sufficiency": "PARTIAL", "summary": "The local trunk lists tagged VLAN 30.",
                 "unresolved": [unresolved]},
    )

    def hva(turn, payload, _):
        if turn == 1:
            return [("learn", {"skill_id": "diagnostic.l2_adjacency"})]
        if turn == 2:
            return [("learn", {"skill_id": "diagnostic.vrrp"}),
                    ("observe", {"device": device, "command": interfaces, "purpose": "Check local link states."})]
        if turn == 3:
            return [("learn", {"skill_id": "diagnostic.stp"})]
        if turn == 4:
            [member] = working_windows(payload, vlan)
            [status] = working_windows(payload, interfaces)
            assert "TG:Eth-Trunk1(U)" in member["text"] and phy in status["text"]
            return [("claim", {"claims": [
                claim(local_fact, basis=[member["evidence_ref"]], verdict="SUPPORTED",
                      rationale="The local port is listed as tagged."),
                claim("Both peers received the advertisements over this trunk.",
                      basis=[status["evidence_ref"]], verdict=assessment, rationale=unresolved),
            ]})]
        if turn == 5:
            return [("observe", {"device": device, "command": "system-view", "purpose": "Check the prohibited CLI boundary."})]
        assert turn == 6
        claims = claim_rows(payload)
        assert claims[local_fact]["evaluations"][0]["status"] == "SUPPORTED"
        return [("report", {"status": assessment, "rationale": unresolved, "unresolved": [unresolved],
                            "basis_refs": [row["version_ref"] for row in claims.values()]})]

    result, _ = await s5.run(fixture, tmp_path / "l2", offline_hva=hva)
    assert result.status == CaseStatus.ABSTAINED
    [report] = events(result, "verification_report")
    assert report["execution_outcome"] == "COMPLETED"
    assert report["conclusion"] == assessment and report["unresolved_conditions"] == [unresolved]
    [delivered] = events(result, "verification_report_delivered")
    assert delivered["unresolved"] == [unresolved]
    assert not result.context_pack.prior_verification_reports[0]["eligible_for_rca"]
    assert len(events(result, "verification_read")) == 1
    assert any(row["outcome"] in {"BLOCKED", "REJECTED"} for row in events(result, "verification_action_result"))
    wire = [json.dumps(request) for request, _ in sdk_role(tmp_path / "l2", "# Hypothesis Verification Agent")]
    assert any("PHY and Protocol as separate fields" in request for request in wire)
    assert any("discarding flag on a port cannot be applied to a VLAN" in request for request in wire)
    assert any("advertisement failing to arrive" in request for request in wire)


@pytest.fixture
def s6_archive():
    import os
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    directory = root / ".anthill/ctbench/20261208-232458-Q1"
    if not (directory / "state.sqlite3").is_file() and os.getenv("ANTHILL_STABILIZATION_Q1_REPLAY") != "1":
        pytest.skip("Latest real Q1 archive required")
    return directory


async def test_latest_historical_gda_claim_is_rejected_on_the_real_wire(typed_archive_handoff, s5, s6_archive, tmp_path):
    from argparse import Namespace

    from run_p3_stabilization_replay import replay

    directory = tmp_path / "recorded-prefix"
    result = await replay(Namespace(
        archive=s6_archive, run_dir=directory, model=s5.MODEL, disable_query_reuse=False, stop_after=10,
    ))
    assert result.status == CaseStatus.ABSTAINED
    recorded_claim = json.loads((directory / "0010-response.json").read_bytes())
    assert recorded_claim["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "claim"
    feedback_wire = json.loads((directory / "0011-request.json").read_bytes())
    assert "TOOL_NOT_EXPOSED" in json.dumps(feedback_wire)
    assert all(row["function"]["name"] != "claim" for row in feedback_wire["tools"])
    assert not any(row["claims"] for row in events(result, "cognition_committed"))
    historical = json.loads((s6_archive / f"{s6_archive.name}.json").read_bytes())
    graph = json.loads((s6_archive / "cognition_graph.json").read_bytes())["cognition_graph"]
    assert sum(node["kind"] == "claim" for node in graph["nodes"]) == 5
    assert all(not edge["target"]["ref"].startswith("claim:") and not edge["source"]["ref"].startswith("claim:")
               for edge in graph["relations"])
    assert any(row["status"] == "ALREADY_IN_CONTEXT" for row in events(result, "evidence_access"))
    assert sum(row["payload"]["status"] == "ALREADY_IN_CONTEXT" for row in historical["diagnosis_trace"]
               if row["kind"] == "evidence_access") == 4


@pytest.mark.parametrize("decision", ["partial", "complete", "complete_with_alternative"])
async def test_latest_q1_controlled_graph_report_and_formal_projection(s5, s6_archive, tmp_path, decision):
    from test_p3_s5_verification import recover, restore

    fixture = s5.q1_fixture(s6_archive, read_turns=(1, 2), proposal_turn=8, goal_turn=11, handoff_turn=6)
    # Cues are optional locators. New Case capture identities are obtained from its Workbench.
    fixture = replace(fixture, goal={**fixture.goal, "reference_cues": []})
    full = decision != "partial"
    with_alternative = decision == "complete_with_alternative"
    supplementary = "display vrrp statistics"
    device = fixture.candidate["hypotheses"][0]["fault_targets"][0]
    update_text = (
        "SYNTHETIC TEST FIXTURE — VRID 6 verification during the affected interval.\n"
        "At both peers the advertisements arrived on Vlanif120 with source 10.1.120.253.\n"
        "Both local receivers discarded the advertisements because the sender IP equaled the local IP.\n"
        "A controlled comparison records successful acceptance with a distinct sender IP.\n"
    )
    if full:
        alias = next(name for name, _ in fixture.replies if name.upper() == device)
        replies = {**fixture.replies, (alias, supplementary): json.dumps({
            "status": "success", "device_name": alias, "command_executed": supplementary, "result": update_text,
        }).encode()}
        fixture = replace(fixture, replies=replies,
                          catalog={**fixture.catalog, device: (*fixture.catalog[device], supplementary)},
                          label="Recorded Q1 captures with explicitly synthetic receive-state supplement")
    property_statement = "The relevant VRRP peers configure the same real address."
    causal_statement = "The equal address caused the VRRP receiver to reject peer advertisements."
    gap = "Arrival and receiver handling during the incident are unobserved."
    limitation = "The observation window is finite."
    other_mechanism = "Independent filtering of VRRP advertisements on the shared forwarding path."
    report_ref = None
    claim_ref = None
    original_span = None
    original_hva_id = None
    actual_gda_ids = set()
    entry = "ip address 10.1.120.253 255.255.255.0"

    def hva(turn, payload, menu):
        nonlocal original_span, original_hva_id
        if turn == 1:
            assert not claim_rows(payload) and {"claim", "relate", "report"} <= menu
            return restore([row for row in payload["context"]["materials"]
                            if row["command"] == s5.SCOPED_CONFIG])
        if turn == 2:
            configs = working_windows(payload, s5.SCOPED_CONFIG)
            assert len(configs) == 2 and all(entry in row["text"] for row in configs)
            [local] = [row for row in configs if row["device"] == device]
            original_span, original_hva_id = local["evidence_ref"], local["source_ref"].removeprefix("receipt:")
            return [("claim", {"claims": [
                claim(property_statement, basis=[row["evidence_ref"] for row in configs],
                      verdict="SUPPORTED", rationale="The full interface blocks give the same real address."),
                claim(causal_statement, verdict="UNDETERMINED", rationale=gap),
            ]})]
        claims = claim_rows(payload)
        if turn == 3 and full:
            return [("observe", {"device": device, "command": supplementary, "purpose": "Discriminate receiver rejection."})]
        if turn == 4 and full:
            [observation] = working_windows(payload, supplementary)
            assert observation["text"] == update_text
            return [("claim", {"claims": [{
                "ref": claims[causal_statement]["version_ref"], "status": "SUPPORTED",
                "rationale": "The controlled receive record identifies the local-address rejection.",
                "basis_refs": [observation["evidence_ref"]],
            }]})]
        if turn == (5 if full else 3):
            [hypothesis] = [row for row in payload["context"]["cognition_graph"]["nodes"]
                            if row["kind"] == "hypothesis"]
            return [("relate", {"relations": [
                {"source_ref": claims[property_statement]["version_ref"], "target_ref": hypothesis["version_ref"],
                 "relation": "GROUNDS", "reason": "Both independently obtained configurations establish the premise."},
                *([{"source_ref": claims[causal_statement]["version_ref"], "target_ref": hypothesis["version_ref"],
                    "relation": "SUPPORTS", "reason": "The observed rejection supplies the mechanism."}] if full else []),
            ]})]
        assert turn == (6 if full else 4)
        return [("report", {
            "status": "SUPPORTED" if full else "PROVISIONAL",
            "basis_refs": [row["version_ref"] for row in claims.values()],
            "rationale": "The controlled receive observation confirms rejection." if full else gap,
            "unresolved": [limitation if full else gap],
        })]

    def gda(turn, payload, menu):
        nonlocal claim_ref, report_ref
        assert "claim" not in menu
        pack = payload["context_pack"]
        actual_gda_ids.update(row["source_ref"].removeprefix("receipt:") for row in material_ranges(payload))
        candidates = pack["epistemic_state"]["hypotheses"]
        primary = next(row["version_ref"] for row in candidates if row["mechanism"] != other_mechanism)
        claims = claim_rows(payload, key="context_pack")
        assert set(claims) == {property_statement, causal_statement}
        claim_ref = claims[property_statement]["version_ref"]
        if turn == 3:
            report = payload["feedback"]
            assert report["unresolved"] == [limitation if full else gap]
            report_ref = report["report_ref"]
            return [("revise", {"ref": primary, "status": report["status"],
                                "rationale": report["rationale"], "report_refs": [report_ref],
                                "basis_refs": [claim_ref]})]
        if with_alternative and turn == 4:
            return [("hypothesize", {"hypotheses": [
                {"mechanism": other_mechanism, "rationale": "Preserve the alternative considered in the Goal.",
                 "fault_targets": [device], "grounds": [claim_ref]},
            ]})]
        if not full:
            return [("respond", {"decision": "partial", "summary": "The duplicate real address is observed.",
                                 "hypotheses": [primary], "reports": [report_ref],
                                 "basis": [original_span, claim_ref], "unresolved": [gap],
                                 "limitations": ["Only local configuration and state have been verified."]})]
        alternatives = []
        if with_alternative:
            other = next(row["version_ref"] for row in candidates if row["mechanism"] == other_mechanism)
            if turn == 6:
                assert payload["admission_feedback"]["code"] == "HYPOTHESIS_WRONG_TYPE"
            alternatives = [{
                "hypothesis_ref": claim_ref if turn == 5 else other, "disposition": "UNRESOLVED",
                "rationale": "An independent filtering condition outside the observed interval was not evaluated.",
                "evidence_refs": [claim_ref],
            }]
        return [("respond", {
            "decision": "complete", "summary": "The configured duplicate real IP caused the observed rejects.",
            "selected": [{"hypothesis": primary, "reports": [report_ref], "anchor": {
                "device": device, "object": "Vlanif120", "entry": entry, "evidence": original_span,
                "fault_kind": "INCORRECT",
                "fault_reason": "interface IP error",
            }}],
            "basis": [original_span, claim_ref], "alternatives": alternatives,
            "explained_symptoms": ["The configured equality caused peer advertisements to be discarded, leaving two Masters."],
            "limitations": [limitation], "unresolved": ["Off-interval forwarding was not measured."],
        })]

    result, store = await s5.run(fixture, tmp_path / decision, offline_hva=hva, offline_gda=gda)
    assert result.status == CaseStatus.COMPLETED
    diagnosis = result.diagnosis_result
    assert diagnosis.diagnostic_decision == ("complete" if full else "partial")
    assert bool(diagnosis.proposal.alternatives) == with_alternative
    assert diagnosis.proposal.limitations and diagnosis.proposal.unresolved
    assert len(events(result, "diagnosis_turn_rejected")) == int(with_alternative)
    if with_alternative:
        [alternative] = diagnosis.proposal.alternatives
        assert alternative.disposition == "UNRESOLVED"
        assert alternative.hypothesis_ref not in diagnosis.proposal.selected_hypotheses
    if full:
        assert result.rendered_answer == f"{device};Vlanif120;interface IP error"
    lookup = {row.reference: row for row in diagnosis.basis_bindings}
    assert len(lookup) == len(diagnosis.basis_bindings)
    index = stored_material(store, result.case_id)
    original_span = index[original_span]
    original_hva_id = index[original_hva_id].removeprefix("receipt:")
    actual_gda_ids = {index[ref].removeprefix("receipt:") for ref in actual_gda_ids}
    direct, claim_binding, adopted = lookup[original_span], lookup[claim_ref], lookup[report_ref]
    assert direct.claims == claim_binding.claims
    assert direct.sources[0].citation_receipt_ids
    assert set(direct.sources[0].citation_receipt_ids) <= actual_gda_ids
    assert original_hva_id not in direct.sources[0].citation_receipt_ids
    assert all(original_hva_id in next(source for source in binding.sources
                                       if source.span and source.span.span_id == original_span).citation_receipt_ids
               for binding in (claim_binding, adopted))
    [prior] = result.context_pack.prior_verification_reports
    assert prior["adopted_in_response"] and prior["adopted_in_revise"] and prior["delivered"]
    assert prior["eligible_for_rca"] == full
    recovered = await recover(s5, fixture, result, store)
    assert recovered["diagnosis_result"] == diagnosis.model_dump(mode="json")
    assert recovered["current_epistemic"]["verification_reports"] == [prior]
    graph = recovered["current_epistemic"]["cognition_graph"]
    assert any(row["relation"] == "GROUNDS" and row["source"]["ref"] == original_span
               and row["target"]["ref"] == claim_binding.claims[0].ref for row in graph["relations"])
    assert any(row["relation"] == "GROUNDS" and row["source"]["ref"] == claim_binding.claims[0].ref
               and row["target"]["ref"].startswith("hyp:") for row in graph["relations"])
    assert sum(row["relation"] == "SUPPORTS" for row in graph["relations"]) == int(full)
    assert result.termination["verification_budget_limits"]["LLM_CALL"] == 36
    assert not (tmp_path / decision / "paid.jsonl").exists()
