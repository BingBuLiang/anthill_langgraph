"""RCA selection against real REPORT envelopes, proof and delivery.

The older unit fixture seeded a shadow REPORT body and replaced the producer
authority check. The remaining complementary rejection controls run through
test_c3_report_authority (target/version/current material, premise, id-only and
failed delivery) and the C07 suites (current/hidden refutations and explicit
independent review). This suite verifies selection across distinct hypotheses,
grounding rejection at creation, and full-mechanism outcomes which are not
eligible even when actually delivered.
"""

import json

from native_tool_fixture import stored_material
import pytest
from test_p4_a_1_vertical_slices import inspect_stdout
from test_runtime_p01 import SCOPING, completion, run_case, tools_reply

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.orchestration import turn_admission
from anthill.case.orchestration.report_admission import (
    committed_report,
    report_delivery_record_matches,
    require_independent_reports,
)
from anthill.contracts.communication import AgentEndpoint, ReportEnvelope
from anthill.contracts.errors import ContractViolation

ENTRY = "route-map FROM-ISP deny 5"
QUESTIONS = (
    "Does the active import policy drop the prefix?",
    "Does the second policy condition apply to the prefix?",
)


@pytest.mark.parametrize("second_outcome", [
    "SUPPORTED", "PROVISIONAL", "PARTIAL", "UNGROUNDED", "TARGET_REVISION", "RATIONALE_ONLY", "RESTORED", "INDEX_ONLY",
])
async def test_rca_checks_each_selected_mechanism_with_envelope_authority(
    tmp_path, monkeypatch, second_outcome,
):
    # Hold report production, acknowledgement and the final gate constant. Only the
    # last GDA request varies between history, restored bodies and readiness alone.
    placement = second_outcome
    if placement in {"RESTORED", "INDEX_ONLY"}:
        second_outcome = "RATIONALE_ONLY"
    refs = {}
    stages = {"gda": 0, "hva": [0, 0]}
    checks = []
    errors = []
    admit_response = turn_admission.admit_response

    def inspect_admission(projector, turn, **kwargs):
        candidate = admit_response(projector, turn, **kwargs)
        if turn.action.kind != "ABSTAIN":
            return candidate
        session = projector.session
        first, second = refs["subjects"]
        one, two = refs["reports"]
        with session.store.transaction(write=False) as tx:
            journal = tx.diagnosis_events(session.case.case_id)
            commits = [row for row in journal if row["kind"] == "verification_report"]
            confirmations = [row["payload"] for row in journal
                             if row["kind"] == "verification_report_delivered"]
            assert len(commits) == len(confirmations) == 2
            sources = []
            owners = []
            for event, expected, confirmation in zip(commits, (one, two), confirmations, strict=True):
                pointer = event["payload"]
                assert "rationale" not in pointer and "basis_refs" not in pointer
                report = committed_report(tx, session.case.case_id, pointer)
                assert report.report_ref == expected
                assert report_delivery_record_matches(report, confirmation)
                assert confirmation["invocation"]
                envelope = tx.communication(
                    session.case.case_id, pointer["communication_ref"],
                    receiver=AgentEndpoint(
                        role="diagnosis.general", execution_ref=pointer["receiver_ref"],
                    ),
                )
                assert isinstance(envelope, ReportEnvelope)
                assert envelope.sender.execution_ref == report.assignment_ref
                proof = event["epistemic_commit"]["communication_sources"]
                assert envelope.correlation_ref in proof["communications"]
                assert stored_material(session.store, session.case.case_id)[refs["observation"]] in {pin[0] for pin in proof["observations"]}
                [basis] = report.material
                assert basis.ref.startswith("receipt:")
                sources.append(basis.ref)
                owners.append(report.assignment_ref)
                [receipt] = [
                    row["payload"] for row in journal
                    if row["kind"] == "evidence_window_delivered"
                    and "receipt:" + row["payload"]["receipt_id"] == basis.ref
                ]
                assert receipt["actor"] == report.assignment_ref and receipt["substantive"]
            assert len(set(sources)) == len(set(owners)) == 2

            def require(selected, reports):
                return require_independent_reports(
                    session, selected, reports, projector.cognition_material, tx=tx,
                )

            if second_outcome == "TARGET_REVISION":
                revised = session.epistemic.hypothesis(second)
                assert revised.mechanism_version == 2 and revised.fault_targets == ("ISP",)
                original = committed_report(tx, session.case.case_id, commits[1]["payload"])
                assert original.target_version == 1 and original.fault_targets == ("CE",)
                assert original.mechanism == revised.mechanism
            require((first,), (one,))
            missing = ("RCA_REPORT_CITATION_REQUIRED"
                       if second_outcome in {"SUPPORTED", "UNGROUNDED", "RATIONALE_ONLY"}
                       else "RCA_INDEPENDENT_HVA_REPORT_REQUIRED")
            with pytest.raises(ContractViolation, match=missing):
                require((first, second), (one,))
            with pytest.raises(ContractViolation, match="RCA_REPORT_TARGET_MISMATCH"):
                require((first,), (two,))
            with pytest.raises(ContractViolation, match="RCA_INVALID_REPORT_REFERENCE"):
                require((first,), (one, two))
            with pytest.raises(ContractViolation, match="RCA_DUPLICATE_REPORT_REFERENCE"):
                require((first,), (one, one))
            if second_outcome in {"SUPPORTED", "UNGROUNDED", "RATIONALE_ONLY"}:
                require((first, second), (one, two))
            else:
                expected_error = {
                    "PROVISIONAL": "RCA_REPORT_NOT_SUPPORTED",
                    "PARTIAL": "RCA_REPORT_NOT_INDEPENDENT",
                    "TARGET_REVISION": "RCA_REPORT_MECHANISM_CHANGED",
                }[second_outcome]
                with pytest.raises(ContractViolation, match=expected_error):
                    require((first, second), (one, two))
        checks.append("production RCA gate exercised before the terminal transaction")
        return candidate

    monkeypatch.setattr(turn_admission, "admit_response", inspect_admission)

    def look():
        return tools_reply("look", {"request": inspect_stdout(refs["observation"], ENTRY)["request"]})

    if placement in {"RESTORED", "INDEX_ONLY"}:
        from anthill.diagnosis.agents.structured import ModelDelivery

        render = ModelDelivery.render

        def omit_history(delivery, messages, *, history_selection=None):
            if stages["gda"] == 5:
                history_selection = ()
            return render(delivery, messages, history_selection=history_selection)

        monkeypatch.setattr(ModelDelivery, "render", omit_history)
    if placement in {"RATIONALE_ONLY", "INDEX_ONLY"}:
        from anthill.case.orchestration.context_projector import DiagnosisContextProjector

        model_input = DiagnosisContextProjector.model_input

        def fold_reports(projector, context):
            view = model_input(projector, context)
            if stages["gda"] == 5:
                view.pop("verification_reports", None)
            return view

        monkeypatch.setattr(DiagnosisContextProjector, "model_input", fold_reports)

    def reply(request):
        assert request.url.host == "fixture.invalid"
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            index = QUESTIONS.index(payload["goal"]["question"])
            stages["hva"][index] += 1
            round_ = stages["hva"][index]
            if round_ == 1:
                return look()
            [window] = [row for row in material_ranges(payload)
                        if row["ref"] == refs["observation"] and ENTRY in row["text"]]
            params = {
                "status": "PROVISIONAL" if index == 1 and second_outcome == "PROVISIONAL"
                else "SUPPORTED",
                "rationale": f"The observed import policy has a matching deny sequence for condition {index + 1}.",
                "basis_refs": [window["source_ref"]],
            }
            refs.setdefault("rationales", set()).add(params["rationale"])
            if index == 1 and second_outcome == "PARTIAL":
                params["incomplete"] = True
            if index == 1 and second_outcome == "UNGROUNDED":
                if round_ == 2:
                    return tools_reply("report", params | {"basis_refs": []})
                assert round_ == 3
                assert "REPORT_EVIDENCE_BASIS_REQUIRED" in json.dumps(messages)
            return tools_reply("report", params)

        stages["gda"] += 1
        turn = stages["gda"]
        if turn == 1:
            return tools_reply("observe", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Inspect the inbound policy.",
            })
        if turn == 2:
            [origin] = [row for row in material_ranges(payload) if ENTRY in row["text"]]
            refs["observation"] = origin["ref"]
            return tools_reply("hypothesize", {"hypotheses": [
                {"mechanism": "The active peer discards the advertised route.",
                 "rationale": "Check the active import policy.", "fault_targets": ["CE"]},
                {"mechanism": "A second local policy condition rejects the route.",
                 "rationale": "Independently check policy matching.", "fault_targets": ["CE"]},
            ]})
        hypotheses = payload["context_pack"]["epistemic_state"]["hypotheses"]
        assert len(hypotheses) == 2
        refs["subjects"] = tuple(row["ref"] for row in hypotheses)
        refs.setdefault("reports", [])
        if turn in {4, 5}:
            body = payload["feedback"]
            assert body["target_ref"] == refs["subjects"][turn - 4]
            assert body["status"] == (
                "PROVISIONAL" if turn == 5 and second_outcome == "PROVISIONAL" else "SUPPORTED"
            )
            assert body["execution_outcome"] == (
                "PARTIAL" if turn == 5 and second_outcome == "PARTIAL" else "COMPLETED"
            )
            refs["reports"].append(body["report_ref"])
        if turn in {3, 4}:
            index = turn - 3
            return tools_reply("verify", {
                "coverage": "full_mechanism", "purpose": "confirm",
                "target_hypotheses": [hypotheses[index]["version_ref"]], "focus_devices": ["CE"],
                "question": QUESTIONS[index], "rationale": "Compare the candidate with the evidence.",
            })
        if turn == 5 and second_outcome == "RATIONALE_ONLY":
            return tools_reply("revise", {
                "ref": hypotheses[1]["version_ref"],
                "rationale": "The same peer policy remains the subject after checking the import rule.",
            })
        if turn == 6 and second_outcome == "RATIONALE_ONLY":
            if placement in {"RESTORED", "INDEX_ONLY"}:
                assert payload["interaction_history_omission"]["input_capacity"] > 0
                assert not any(
                    call["function"]["name"] == "verify"
                    for row in messages for call in row.get("tool_calls", ())
                )
                assert len(refs["rationales"]) == 2
                for rationale in refs["rationales"]:
                    assert json.dumps(messages).count(rationale) == int(placement == "RESTORED")
            if placement == "RESTORED":
                assert {r["report_ref"] for r in payload["context_pack"]["verification_reports"]
                        if r.get("applicable", True)} == set(refs["reports"])
            else:
                assert not payload["context_pack"].get("verification_reports")
            readiness = payload["context_pack"]["conclusion_readiness"][refs["subjects"][1]]
            assert readiness["eligible_hva_report_refs"] == [refs["reports"][1]]
        if turn == 5 and second_outcome == "TARGET_REVISION":
            return tools_reply("revise", {
                "ref": hypotheses[1]["version_ref"], "fault_targets": ["ISP"],
                "rationale": "The previous fault attribution is no longer the selected target.",
            })
        assert turn == (6 if second_outcome in {"TARGET_REVISION", "RATIONALE_ONLY"} else 5)
        return tools_reply("abstain", {"reason": "This fixture does not request a final RCA."})

    def provider(request):
        try:
            return reply(request)
        except Exception as error:
            errors.append(error)
            raise

    result, _ = await run_case(tmp_path, monkeypatch, provider, devices=("CE", "ISP"))
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain", result.termination
    assert stages == {
        "gda": 6 if second_outcome in {"TARGET_REVISION", "RATIONALE_ONLY"} else 5,
        "hva": [2, 3 if second_outcome == "UNGROUNDED" else 2],
    }
    assert len(checks) == 1
