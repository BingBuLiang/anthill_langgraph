"""C07 receiver fault injection with genuine SDK/SQLite observations and REPORTs."""

import json

import pytest
from test_p4_a_1_vertical_slices import inspect_stdout
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from anthill.case.orchestration.report_admission import committed_report
from anthill.case.diagnosis_trace import recover_diagnosis_trace
from anthill.case.orchestration import turn_admission, verification_runner
from anthill.case.orchestration.context_projector import DiagnosisContextProjector
from anthill.case.references import ReferenceIssue
from anthill.contracts.enums import BudgetResource, CaseStatus


PRIVATE_REASON = "Fixture private REFUTED assessment: peer observations dispute the proposed mechanism."
CONFIG_LINE = "route-map FROM-ISP deny 5"
AUTHORITY_EVENTS = {"cognition_committed", "verification_report", "verification_report_delivered"}


def read_bgp_config(device):
    return tools_reply("observe", {
        "device": device, "operation": "READ_DEVICE_CONFIG",
        "args": {"section": "bgp"}, "purpose": "Inspect the observed policy binding.",
    })


@pytest.mark.parametrize("condition", [
    "recipient_allowed", "recipient_denied", "source_invalidated", "late_recipient_denial",
])
async def test_c07_refutation_authority_is_not_the_recipient_view(tmp_path, monkeypatch, condition):
    """Induce a receiver-only denial, not an unproven production ACL transition.

    Both assignments run real REPORT admission and persistence. Only the receiver
    resolver is fault-injected; the invalidation control changes the actual store
    instead. No report, receipt, expected authority state, or disclosure path is mocked.
    """
    original_material = DiagnosisContextProjector.cognition_material
    original_commit = verification_runner._VerificationAssignmentSession.commit
    original_admit = turn_admission.admit_response
    collected = {}
    gda_wires = []
    errors = []
    source_invalidated = condition in {"source_invalidated", "late_recipient_denial"}
    should_complete = condition == "source_invalidated"

    def receiver_material(projector, ref, field, *, delivered=False):
        if (
            (condition == "recipient_denied" and ref in collected.get("private_refs", ()))
            or (collected.get("late_denial") and ref == collected.get("support_basis"))
        ):
            collected.setdefault("receiver_denials", []).append(ref)
            raise ReferenceIssue("EVIDENCE_RECEIPT", "OUTSIDE_SCOPE", field, ref)
        return original_material(projector, ref, field, delivered=delivered)

    def record_report(worker, report, interruption):
        original_commit(worker, report, interruption)
        if report is None:
            return
        if report.conclusion == "SUPPORTED":
            [pin] = report.material
            collected["support_basis"] = pin.ref
            return
        if report.conclusion != "REFUTED":
            return
        session = worker.runner.session
        [observation] = report.observation_refs
        [pin] = report.material
        assert pin.ref.startswith("receipt:")
        assert observation != collected["ce_observation"]
        collected.update(
            private_report=report.report_ref,
            private_refs=(pin.ref,),
            refutation_source=observation,
        )
        if source_invalidated:
            with session.store.transaction() as tx:
                tx.mark_evidence_invalid(
                    session.case.case_id, f"ev:{observation}:raw-cli", "C07 fixture invalidated its source",
                )

    def inspect_complete_admission(projector, turn, **kwargs):
        candidate, issue = original_admit(projector, turn, **kwargs)
        if turn.action.kind == "CONCLUDE":
            session = projector.session
            with session.store.transaction(write=False) as tx:
                _, ledger = tx.budget(session.case.case_id, "VERIFICATION")
                collected["at_complete_admission"] = dict(ledger.used)
                collected["authority_before_commit"] = tuple(
                    row for row in tx.diagnosis_events(session.case.case_id) if row["kind"] in AUTHORITY_EVENTS
                )
            collected["complete_preflight"] = candidate is not None
            if condition == "late_recipient_denial":
                assert candidate is not None, issue
                # Change only the receiver authority for an adopted support pin after
                # complete preflight; all persisted evidence and authority events stay fixed.
                collected["late_denial"] = True
        return candidate, issue

    monkeypatch.setattr(DiagnosisContextProjector, "cognition_material", receiver_material)
    monkeypatch.setattr(verification_runner._VerificationAssignmentSession, "commit", record_report)
    monkeypatch.setattr(turn_admission, "admit_response", inspect_complete_admission)

    def handle(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            refute = payload["goal"]["question"].startswith("Challenge")
            device = "ISP" if refute else "CE"
            material = next((row for row in payload.get("evidence_working_set", ())
                             if row["device"] == device and CONFIG_LINE in row["text"]), None)
            if material is None:
                if refute and "isp_read_sent" not in collected:
                    collected["isp_read_sent"] = True
                    return read_bgp_config(device)
                if refute:
                    [source] = [row["observation_id"] for row in payload["context"]["observation_summary"]
                                if row["device"] == "ISP"]
                else:
                    source = collected["ce_observation"]
                return tools_reply("inspect_evidence", {
                    "request": inspect_stdout(source, CONFIG_LINE)["request"],
                })
            return tools_reply("report", {
                "status": "REFUTED" if refute else "SUPPORTED",
                "basis_refs": ["receipt:" + material["receipt_id"]],
                "rationale": PRIVATE_REASON if refute else "The observed import policy denies the target prefix.",
            })

        gda_wires.append(wire)
        number = len(gda_wires)
        if number == 1:
            return read_bgp_config("CE")
        if number == 2:
            window = next(row for row in payload["evidence_working_set"] if CONFIG_LINE in row["text"])
            collected["ce_observation"] = window["observation_id"]
            collected["ce_span"] = window["evidence_ref"]
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": "The import policy denies the incoming route.",
                "rationale": "The peer uses the policy with the deny sequence.",
                "fault_targets": ["CE"],
            }]})
        if number in {3, 4}:
            [hypothesis] = payload["context_pack"]["epistemic_state"]["hypotheses"]
            collected["hypothesis"] = hypothesis["version_ref"]
            if number == 4:
                assert payload["feedback"]["status"] == "SUPPORTED"
                collected["support"] = payload["feedback"]["report_ref"]
            return tools_reply("verify", {
                "target_hypotheses": [collected["hypothesis"]], "coverage": "full_mechanism",
                "purpose": "confirm" if number == 3 else "challenge",
                "focus_devices": ["CE"] if number == 3 else ["ISP"],
                "question": ("Confirm" if number == 3 else "Challenge") + " the inbound policy mechanism.",
                "rationale": "Independently check the proposed cause of the missing route.",
            })
        if number == 5:
            assert collected["private_report"]
            return tools_reply("respond", {
                "decision": "complete", "summary": "The import policy denies the incoming route.",
                "selected": [{
                    "hypothesis": collected["hypothesis"], "reports": [collected["support"]],
                    "anchor": {
                        "device": "CE", "object": "FROM-ISP", "entry": CONFIG_LINE,
                        "fault_kind": "INCORRECT",
                        "evidence": collected["ce_span"],
                    },
                }],
                "basis": [collected["ce_span"]],
                "explained_symptoms": ["The denied route cannot enter the local RIB."],
            })
        assert number == 6 and not should_complete
        collected["issue"] = payload["admission_feedback"]
        return tools_reply("respond", {
            "decision": "abstain", "summary": "No supported complete diagnosis can be submitted.",
        })

    def provider(request):
        try:
            return handle(request)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await run_case(tmp_path, monkeypatch, provider, devices=("CE", "ISP"))
    if errors:
        raise errors[0]

    assert len(events(result, "verification_started")) == 2
    with store.transaction(write=False) as tx:
        trace = tx.diagnosis_events(result.case_id)
        [refuted] = [e["payload"] for e in trace if e["kind"] == "verification_report"
                     and e["payload"]["conclusion"] == "REFUTED"]
        assert refuted["report_ref"] == collected["private_report"]
        assert "rationale" not in refuted
        formal = committed_report(tx, result.case_id, refuted)
        assert formal.rationale == PRIVATE_REASON
        assert [row.ref for row in formal.material] == list(collected["private_refs"])
        [evidence] = [row for row in tx.evidence(result.case_id, include_invalid=True)
                      if row.observation_id == collected["refutation_source"]]
        assert bool(tx.invalidations(result.case_id, evidence.evidence_id)) == source_invalidated
        decisions = [e["payload"]["diagnostic_decision"] for e in trace if e["kind"] == "diagnosis_turn"
                     and e["payload"].get("diagnostic_decision")]
        _, ledger = tx.budget(result.case_id, "VERIFICATION")
        at_admission = collected["at_complete_admission"]
        for resource in (BudgetResource.NETWORK_READ, BudgetResource.MODEL_RAW_BYTES, BudgetResource.EVIDENCE_ACCESS):
            assert ledger.used.get(resource, 0) == at_admission.get(resource, 0)
        assert ledger.used[BudgetResource.NETWORK_READ] == 2
        assert ledger.used[BudgetResource.LLM_CALL] - at_admission[BudgetResource.LLM_CALL] == int(not should_complete)

    if condition == "recipient_allowed":
        assert not collected.get("receiver_denials")
        assert not collected["complete_preflight"]
        assert collected["issue"]["code"] == "RCA_CONTESTED_MECHANISM"
        assert result.status == CaseStatus.ABSTAINED and decisions == ["abstain"]
        assert refuted["report_ref"] in {
            row["report_ref"] for row in events(result, "verification_report_delivered")
        }
    elif condition == "recipient_denied":
        assert collected["receiver_denials"]
        assert not collected["complete_preflight"]
        assert collected["issue"]["code"] == "RCA_INDEPENDENT_HVA_REPORT_REQUIRED"
        assert result.status == CaseStatus.ABSTAINED and decisions == ["abstain"]
        forbidden = (refuted["report_ref"], PRIVATE_REASON, *collected["private_refs"],
                     *(ref.removeprefix("receipt:") for ref in collected["private_refs"]))
        for turn, wire in enumerate(gda_wires, 1):
            for message in wire["messages"]:
                outbound = json.dumps(message, sort_keys=True)
                assert not any(private in outbound for private in forbidden), (
                    turn, message["role"], [private for private in forbidden if private in outbound],
                )
        assert refuted["report_ref"] not in {
            row["report_ref"] for row in events(result, "verification_report_delivered")
        }
    elif condition == "late_recipient_denial":
        assert collected["support_basis"] in collected["receiver_denials"]
        assert collected["complete_preflight"]
        assert tuple(row for row in trace if row["kind"] in AUTHORITY_EVENTS) == collected["authority_before_commit"]
        assert collected["issue"]["code"] == "DECISION_REPORT_OR_COGNITION_AUTHORITY_CHANGED"
        assert result.status == CaseStatus.ABSTAINED and decisions == ["abstain"]
    else:
        assert collected["complete_preflight"]
        assert result.status == CaseStatus.COMPLETED and decisions == ["complete"]
        assert result.diagnosis_result.proposal.report_refs == (collected["support"],)

    assert recover_diagnosis_trace(store, result.case_id)["diagnostic_decision"] == decisions[0]
