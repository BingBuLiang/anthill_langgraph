"""Open handoff and optional deterministic verification through native SDK calls."""

import json

from test_p4_a_1_vertical_slices import inspect_stdout
from test_runtime_p01 import PREFIX, READ_ROUTE, ROUTE_SCOPE, SCOPING, completion, events, run_case, tools_reply

from anthill.contracts.enums import BudgetResource, CaseStatus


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
            receipt = next(row["receipt_id"] for row in payload["evidence_working_set"]
                           if PREFIX in row["text"])
            return tools_reply("report", {"status": "SUPPORTED", "basis_refs": ["receipt:" + receipt],
                                          "rationale": "The local route is present with a selected next hop."})
        gda.append(payload)
        pack = payload["context_pack"]
        if len(gda) == 1:
            return tools_reply("read_network", READ_ROUTE)
        if len(gda) == 2:
            [item] = pack["evidence_summary"]
            refs.update(evidence=item["evidence_id"], observation=item["observation_id"])
            return tools_reply("inspect_evidence", {"request": inspect_stdout(
                refs["observation"], PREFIX,
            )["request"]})
        if len(gda) == 3:
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "mechanism": "The route is installed and selected for the destination.",
                "rationale": "Check the next hop and selected route.", "fault_targets": ["CE"],
            }]})
        if len(gda) == 4:
            [hypothesis] = pack["epistemic_state"]["hypotheses"]
            refs["hypothesis"] = hypothesis["ref"]
            return tools_reply("verify_open", {
                "goal": {"mode": "full_mechanism", "hypothesis": refs["hypothesis"]},
                "targets": [{"device": "CE", **ROUTE_SCOPE, "prefix": PREFIX}, {"device": "CE"}],
            })
        if len(gda) == 5:
            refs["report"] = payload["feedback"]["report_ref"]
            return tools_reply("revise_hypothesis", {"ref": refs["hypothesis"], "status": "SUPPORTED",
                                                    "report_refs": [refs["report"]]})
        return tools_reply("conclude", {
            "selected_hypotheses": [refs["hypothesis"]], "report_refs": [refs["report"]],
            "anchors": [{
                "hypothesis_ref": refs["hypothesis"], "kind": "NON_CONFIGURATION", "device": "CE",
                "localization": "The selected CE route", "evidence_ref": refs["evidence"],
                "contribution": "CE has a selected route to the destination.",
            }],
            "causal_adequacy": {"rationale": "The observed route matches the destination.",
                                "evidence_refs": [refs["evidence"]]},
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
    assert hypothesis.evidence_assessment == "SUPPORTED"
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
            return tools_reply("verify_open", {
                "goal": {"mode": "premise", "question": "What is CE's configuration?"},
                "cli_reads": [{"device": "CE", "command": "show running-config bgpd"}],
                "targets": [{"device": "CE"}],
            })
        return tools_reply("abstain", {"reason": "The configuration read is unauthorized."})

    result, store = await run_case(tmp_path, monkeypatch, provider, operations={"READ_BGP_ROUTE"})
    assert result.status is CaseStatus.ABSTAINED and not verifier
    assert not events(result, "verification_read")
    [report] = events(result, "verification_report")
    assert report["execution_outcome"] == "BLOCKED"
    assert report["stop_reason"] == "UNSUPPORTED"
    assert report.get("report_ref") is None
    assert report["assignment_ref"].startswith("unissued:")
    with store.transaction(write=False) as tx:
        assert not tx.observations(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used.get(BudgetResource.NETWORK_READ, 0) == 0
        assert not budget.reservations


async def exercise_formal_assignment(tmp_path, monkeypatch, *, check):
    seen = []

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        menu = {row["function"]["name"] for row in wire["tools"]}
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            if "formal" in seen:
                return tools_reply("report", {"status": None, "rationale": "The route check has returned."})
            assert "check_claims" in menu
            payload = json.loads(wire["messages"][-1]["content"])
            catalog = payload["verification_capabilities"]
            assert catalog and all(
                item["authorized_operations"] == ["READ_BGP_ROUTE"] for item in catalog
            )
            seen.append("formal")
            if check:
                [target] = payload["exact_targets"]
                [predicate] = catalog
                return tools_reply(
                    "check_claims",
                    {
                        "claims": [
                            {
                                "role": "DECISIVE",
                                "relevance": "Resolve presence of the selected route.",
                                "claim": {
                                    "predicate": predicate["predicate"],
                                    "subject": {
                                        "object_type": predicate["object_type"],
                                        "identity": target,
                                    },
                                    "scope": {
                                        k: target[k] for k in ("device", "vrf", "afi_safi", "table")
                                    },
                                },
                            }
                        ]
                    },
                )
            return tools_reply("report", {"status": None, "rationale": "No outstanding proof was discharged."})
        if not seen:
            seen.append("general")
            assert "verify_formal" in menu
            return tools_reply("verify_formal", {
                "requested_operation": "READ_BGP_ROUTE",
                "goal": {"mode": "premise", "question": "Is the route present?"},
                "targets": [{"device": "CE", "vrf": "default", "afi_safi": "ipv4",
                             "table": "loc_rib", "prefix": "10.10.10.0/24"}],
            })
        return tools_reply("abstain", {"reason": "Insufficient support."})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED and seen == ["general", "formal"]
    with store.transaction(write=False) as tx:
        if check:
            [source] = tx.observations(result.case_id)
            assert source.operation == "READ_BGP_ROUTE" and source.raw_output_refs
        return tx.findings(result.case_id)


async def test_formal_enabled(tmp_path, monkeypatch):
    assert not await exercise_formal_assignment(tmp_path, monkeypatch, check=False)


async def test_formal_catalog_supports_authorized_checker(tmp_path, monkeypatch):
    [finding] = await exercise_formal_assignment(tmp_path, monkeypatch, check=True)
    # This adapter retains raw stdout. It has not issued a typed route witness.
    assert finding.checker_id == "core.exists.v1"
    assert finding.assertion_truth.value == "UNKNOWN"
    assert finding.reason_code == "PROOF_INSUFFICIENT"
    assert "bgp_route.witness" in finding.missing_requirements and not finding.evidence_refs
