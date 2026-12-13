"""Open handoff and optional deterministic verification through native SDK calls."""

import json

from test_p4_a_1_vertical_slices import inspect_stdout
from test_runtime_p01 import PREFIX, READ_ROUTE, ROUTE_SCOPE, SCOPING, completion, events, run_case, tools_reply

from gda_fixtures import material_index

from anthill.workbench.projection import material_ranges
from anthill.case.records import CaseStatus
from anthill.host.resources import BudgetResource


async def test_direct_report_supports_non_configuration_conclusion(tmp_path, monkeypatch):
    gda, hva = [], []
    refs = {}

    def handle(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            hva.append(payload)
            if len(hva) == 1:
                return tools_reply("inspect_evidence", {"request": inspect_stdout(
                    refs["observation"], PREFIX,
                )["request"]})
            receipt = next(row["source_ref"] for row in material_ranges(payload)
                           if PREFIX in row["text"])
            return tools_reply("report", {"status": "SUPPORTED", "basis_refs": [receipt],
                                          "rationale": "The local route is present with a selected next hop."})
        gda.append(payload)
        pack = payload["context_pack"]
        if len(gda) == 1:
            return tools_reply("read_network", READ_ROUTE)
        if len(gda) == 2:
            [item] = material_index(pack)
            refs.update(evidence=item["evidence_id"], observation=item["ref"])
            return tools_reply("inspect_evidence", {"request": inspect_stdout(
                refs["observation"], PREFIX,
            )["request"]})
        if len(gda) == 3:
            window = next(row for row in material_ranges(payload) if PREFIX in row["text"])
            refs["span"] = window["evidence_ref"]
            refs["line"] = next(line.strip() for line in window["text"].splitlines() if PREFIX in line)
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "mechanism": "The route is installed and selected for the destination.",
                "rationale": "Check the next hop and selected route.", "fault_targets": ["CE"],
            }]})
        if len(gda) == 4:
            [hypothesis] = pack["epistemic_state"]["hypotheses"]
            refs["hypothesis"] = hypothesis["ref"]
            return tools_reply("verify_open", {
                "goal": {"mode": "full_mechanism", "hypothesis": hypothesis["version_ref"]},
                "targets": [{"device": "CE", **ROUTE_SCOPE, "prefix": PREFIX}, {"device": "CE"}],
            })
        [current] = pack["epistemic_state"]["hypotheses"]
        if len(gda) == 5:
            refs["report"] = payload["feedback"]["report_ref"]
            refs["verified_version"] = current["version_ref"]
            return tools_reply("revise_hypothesis", {
                "ref": current["version_ref"], "status": "SUPPORTED",
                "report_refs": [refs["report"]],
            })
        assert current["version_ref"] != refs["verified_version"]
        assert current.get("mechanism_version", 1) == 1
        return tools_reply("conclude", {
            "selected_hypotheses": [current["version_ref"]], "report_refs": [refs["report"]],
            "anchors": [{
                "hypothesis_ref": current["version_ref"], "kind": "NON_CONFIGURATION", "device": "CE",
                "localization": "The selected CE route", "entry": refs["line"], "evidence_ref": refs["span"],
                "contribution": "CE has a selected route to the destination.",
            }],
            "causal_adequacy": {"rationale": "The observed route matches the destination.",
                                "evidence_refs": [refs["span"]]},
            "explained_symptoms": ["symptom-1"],
        })

    errors = []

    def provider(request):
        try:
            return handle(request)
        except Exception as error:
            errors.append(error)
            raise

    result, store = await run_case(tmp_path, monkeypatch, provider)
    if errors:
        raise errors[0]
    assert result.status is CaseStatus.COMPLETED, result.diagnosis_trace[-6:]
    assert result.diagnosis_result.proposal.anchors[0].kind == "NON_CONFIGURATION"
    [hypothesis] = result.context_pack.epistemic_state.hypotheses
    assert hypothesis.evidence_assessment == "SUPPORTED" and hypothesis.mechanism_version == 1
    assert result.diagnosis_result.proposal.report_refs == (refs["report"],)
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 1
        assert tx.get(result.case_id).diagnosis_result == result.diagnosis_result


async def test_open_verifier_cannot_read_denied_operation(tmp_path, monkeypatch):
    general = []
    verifier = []

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            verifier.append(payload)
            return tools_reply("report", {"status": None, "rationale": "The material is unavailable."})
        general.append(payload)
        if len(general) == 1:
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": "Configuration affects the route.", "rationale": "Determine the available evidence.",
                "fault_targets": ["CE"],
            }]})
        if len(general) == 2:
            return tools_reply("verify_open", {
                "goal": {"mode": "premise", "question": "What is CE's configuration?",
                         "related_hypotheses": payload["committed_hypothesis_refs"]},
                    "targets": [{"device": "CE"}],
            })
        return tools_reply("abstain", {"reason": "The configuration read is unauthorized."})

    result, store = await run_case(tmp_path, monkeypatch, provider, operations={"READ_BGP_ROUTE"})
    assert result.status is CaseStatus.ABSTAINED and not verifier
    assert not events(result, "verification_read")
    assert not events(result, "verification_report")
    [report] = events(result, "verification_status")
    assert "assignment_ref" not in report and "report_ref" not in report
    assert report["execution_outcome"] == "BLOCKED"
    assert report["stop_reason"] == "NO_AUTHORIZED_VERIFICATION_PATH"
    assert report.get("report_ref") is None
    with store.transaction(write=False) as tx:
        assert not tx.observations(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used.get(BudgetResource.NETWORK_READ, 0) == 0
        assert not budget.reservations
