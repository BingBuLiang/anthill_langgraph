"""Same live Case REPORT recovery over the production Mock SDK and SQLite."""

import json

import httpx
from native_tool_fixture import stored_material
import pytest
from test_p4_a_1_vertical_slices import inspect_stdout
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from anthill.workbench.projection import material_ranges
from anthill.host.context_projector import DiagnosisContextProjector
from anthill.communication.delivery import committed_report, report_delivery_record_matches, report_ref, report_wire
from anthill.evidence.references import ReferenceIssue
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.case.records import CaseStatus
from anthill.host.resources import BudgetResource
from anthill.communication.messages import VerificationReport
from anthill.agents.general_diagnosis import supervisor

CASE = "case:p01"
NEEDLE = "route-map FROM-ISP deny 5"
MECHANISM = "The active CE peer applies a deny entry before route selection."
RATIONALE = "The inbound sequence denies the target prefix matched by the prefix list."
LIMITATION = "The saved configuration does not establish when the policy was installed."
OTHER_ASSIGNMENT = "assignment:p4a-not-issued"
UNTRUSTED_REF = report_ref(OTHER_ASSIGNMENT)
UNTRUSTED_TEXT = "Untrusted producer claims the rule always drops traffic."
UNRELATED = "The route might instead be lost at a different path selection stage."


def _recall(ref):
    return tools_reply("look", {"request": {
        "operation": "recall", "target": {"kind": "cognition", "ref": ref},
    }})


@pytest.mark.parametrize("scenario", (
    "id_only", "absent", "stale_mechanism", "untrusted_producer", "receiver_outside_scope",
))
async def test_live_gda_recovers_same_durable_report_only_on_trusted_delivery(tmp_path, monkeypatch, scenario):
    positive = scenario in {"id_only", "absent"}
    counts = {"general": 0, "verifier": 0, "recall_send": 0}
    seen = {}
    errors = []

    # Interrupt only the disposable direct projection. The actual native
    # actions, authorized look, and durable report/ack/delivery all stay real.
    compact = supervisor._compact_verification_feedback

    def transient_projection(feedback, *args):
        body = compact(feedback, *args)
        if not isinstance(feedback, VerificationReport) or not feedback.report_ref:
            return body
        assert body["report_ref"] == feedback.report_ref
        return None if scenario == "absent" else {
            "request_ref": feedback.request_ref, "report_ref": feedback.report_ref,
        }

    monkeypatch.setattr(supervisor, "_compact_verification_feedback", transient_projection)
    if scenario == "untrusted_producer":
        project = DiagnosisContextProjector.model_input

        def inject_untrusted_report(self, context):
            if counts["general"] >= 4:
                authentic = self.session.completed_reports[seen["goal"]]
                clone = authentic.model_copy(update={
                    "report_ref": UNTRUSTED_REF, "request_ref": "goal:p4a-not-issued",
                    "assignment_ref": OTHER_ASSIGNMENT, "rationale": UNTRUSTED_TEXT,
                })
                self.session.completed_reports[clone.request_ref] = clone
            return project(self, context)

        monkeypatch.setattr(DiagnosisContextProjector, "model_input", inject_untrusted_report)
    if scenario == "receiver_outside_scope":
        material = DiagnosisContextProjector.cognition_material

        def receiver_material(self, ref, field, *, delivered=False):
            # The producer\'s actual durable full report remains authentic;
            # only this one exact basis receipt becomes non-shareable to GDA.
            if seen.get("restrict_receiver") and ref == stored_material(self.session.store, CASE)[seen["hva_receipt"]]:
                seen["denied_checks"] = seen.get("denied_checks", 0) + 1
                raise ReferenceIssue("EVIDENCE_RECEIPT", "OUTSIDE_SCOPE", field, ref)
            return material(self, ref, field, delivered=delivered)

        monkeypatch.setattr(DiagnosisContextProjector, "cognition_material", receiver_material)

    def assert_running_delivery(*, delivered=False):
        with SQLiteDomainStore(tmp_path / "p01.db", read_only=True).transaction(write=False) as tx:
            assert tx.get(CASE).status is CaseStatus.RUNNING
            journal = tx.diagnosis_events(CASE)
            [saved] = [row for row in journal if row["kind"] == "verification_report"]
            assert saved["epistemic_commit"]["assignment"]["assignment_ref"] == saved["payload"]["assignment_ref"]
            assert sum(row["kind"] == "verification_report_delivered" for row in journal) == int(delivered)
            assert "rationale" not in saved["payload"]
            return committed_report(tx, CASE, saved["payload"])

    def lookup(needle):
        return tools_reply("look", {"request": inspect_stdout(seen["observation"], needle)["request"]})

    def pending_index(pack):
        return [row for row in pack["verification_reports"] if row.get("citation") == "RECALL_REQUIRED"]

    def handle(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            counts["verifier"] += 1
            if counts["verifier"] == 1:
                assert seen["gda_receipt"] not in json.dumps(wire)
                return lookup(NEEDLE)
            assert counts["verifier"] == 2
            [window] = [row for row in material_ranges(payload) if NEEDLE in row["text"]]
            assert window["ref"] == seen["observation"]
            seen["hva_receipt"] = window["source_ref"]
            assert seen["hva_receipt"] != seen["gda_receipt"]
            return tools_reply("report", {
                "status": "SUPPORTED", "rationale": RATIONALE, "unresolved": [LIMITATION],
                "basis_refs": [seen["hva_receipt"]],
            })

        turn = counts["general"] + 1
        pack = payload["context_pack"]
        if turn == 6 and positive:
            counts["recall_send"] += 1
            assert assert_running_delivery() == seen["report"]
            feedback = pack["evidence_access_feedback"]
            assert feedback["operation"] == "recall" and feedback["status"] == "OK", feedback
            assert not feedback.get("windows")
            [report] = feedback["verification_reports"]
            assert report.get("applicable", True) is True
            from native_tool_fixture import canonical_values
            index = stored_material(SQLiteDomainStore(tmp_path / "p01.db", read_only=True), CASE)
            assert canonical_values(index, {k: v for k, v in report.items() if k != "applicable"}) == report_wire(seen["report"])
            assert report["rationale"] == RATIONALE and report["unresolved"] == [LIMITATION]
            assert report["basis_refs"] == [seen["hva_receipt"]]
            assert pack["conclusion_readiness"][seen["hypothesis"]]["eligible_hva_report_refs"] == []
            assert pack["epistemic_state"]["hypotheses"][0]["version_ref"] == seen["version"]
            if scenario == "id_only" and counts["recall_send"] == 1:
                return httpx.Response(503, json={"error": "controlled failed REPORT delivery"})

        counts["general"] += 1
        if turn == 1:
            return tools_reply("observe", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Read the inbound routing policy.",
            })
        if turn == 2:
            [window] = [row for row in material_ranges(payload) if NEEDLE in row["text"]]
            seen.update(observation=window["ref"], gda_receipt=window["source_ref"])
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": MECHANISM, "rationale": "The configured deny might explain the missing route.",
                "fault_targets": ["CE"],
            }]})
        if turn == 3:
            [node] = pack["epistemic_state"]["hypotheses"]
            seen.update(hypothesis=node["ref"], version=node["version_ref"])
            return tools_reply("verify", {
                "coverage": "full_mechanism", "purpose": "confirm",
                "target_hypotheses": [node["version_ref"]], "focus_devices": ["CE"],
                "question": "Does the matched CE import policy reject the target prefix?",
                "rationale": "Check the candidate against the effective policy entry.",
            })
        if turn == 4:
            report = assert_running_delivery()
            assert report.conclusion == "SUPPORTED" and report.coverage == "FULL_MECHANISM"
            assert report.target_ref == seen["hypothesis"] and report.target_version == 1
            seen.update(report=report, goal=report.request_ref, ref=report.report_ref)
            assert RATIONALE not in json.dumps(wire)
            if scenario == "absent":
                assert payload.get("feedback") is None
            else:
                assert payload["feedback"] == {"request_ref": seen["goal"], "report_ref": seen["ref"]}
            assert pack["conclusion_readiness"][seen["hypothesis"]]["eligible_hva_report_refs"] == []
            if scenario == "stale_mechanism":
                return tools_reply("revise", {"ref": seen["version"], "mechanism": UNRELATED})
            if scenario == "receiver_outside_scope":
                seen["restrict_receiver"] = True
            return lookup("This literal does not occur in the saved routing configuration.")
        if turn == 5:
            assert assert_running_delivery() == seen["report"]
            assert RATIONALE not in json.dumps(wire)
            if scenario == "stale_mechanism":
                [node] = pack["epistemic_state"]["hypotheses"]
                assert node["version_ref"] != seen["version"] and node["mechanism"] == UNRELATED
            if scenario in {"stale_mechanism", "receiver_outside_scope"}:
                assert all(row.get("report_ref") != seen["ref"] for row in pack["verification_reports"])
                return _recall(seen["ref"])
            [entry] = pending_index(pack)
            assert entry == {
                "report_ref": seen["ref"], "target_ref": seen["hypothesis"], "target_version": 1,
                "coverage": "FULL_MECHANISM", "availability": "RETRIEVABLE", "citation": "RECALL_REQUIRED",
            }
            assert UNTRUSTED_REF not in json.dumps(wire) and UNTRUSTED_TEXT not in json.dumps(wire)
            return _recall(seen["ref"] if positive else UNTRUSTED_REF)
        if turn == 6 and not positive:
            assert assert_running_delivery() == seen["report"]
            feedback = pack["evidence_access_feedback"]
            assert feedback["status"] == "REJECTED" and feedback["code"] == "RECALL_UNAVAILABLE", feedback
            assert not feedback.get("verification_reports")
            requested = UNTRUSTED_REF if scenario == "untrusted_producer" else seen["ref"]
            assert requested not in json.dumps(feedback)
            assert RATIONALE not in json.dumps(wire) and UNTRUSTED_TEXT not in json.dumps(wire)
        elif turn == 6:
            assert positive
            # Independent new cognition permits one more request to prove that
            # the report's receipt did not itself revise or assess the old H.
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": UNRELATED, "rationale": "Retain another candidate without assessing it.",
                "fault_targets": ["CE"],
            }]})
        else:
            assert turn == 7 and positive
            assert assert_running_delivery(delivered=True) == seen["report"]
            assert not pending_index(pack)
            [original] = [row for row in pack["epistemic_state"]["hypotheses"]
                          if row["ref"] == seen["hypothesis"]]
            assert original["version_ref"] == seen["version"] and original.get("evidence_assessment") is None
        return tools_reply("respond", {
            "decision": "abstain", "summary": "The incident conditions are not established.",
        })

    def provider(request):
        try:
            return handle(request)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await run_case(tmp_path, monkeypatch, provider)
    if errors:
        raise errors[0]
    assert result.status is CaseStatus.ABSTAINED, result.termination
    assert counts == {
        "general": 7 if positive else 6, "verifier": 2,
        "recall_send": 2 if scenario == "id_only" else int(positive),
    }
    assert len(events(result, "verification_assignment")) == len(events(result, "verification_started")) == 1
    assert not events(result, "verification_read")
    if scenario == "receiver_outside_scope":
        assert seen["denied_checks"] >= 2
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(CASE, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == 1
        assert len(tx.observations(CASE)) == 1
        journal = tx.diagnosis_events(CASE)
        [created] = [row for row in journal if row["kind"] == "verification_report"]
        assert committed_report(tx, CASE, created["payload"]) == seen["report"]
    received = [row for row in journal if row["kind"] == "verification_report_delivered"]
    if positive:
        [receipt] = [row["payload"] for row in received]
        assert report_delivery_record_matches(seen["report"], receipt)
        [ack] = [row for row in journal if row["kind"] == "model_response_acknowledged"
                 and row["payload"]["invocation"] == receipt["invocation"]]
        assert journal.index(created) < journal.index(ack) < journal.index(received[0])
        assert ack["payload"]["role"] == "diagnosis.general"
        assert (":retry:" in receipt["invocation"]) is (scenario == "id_only")
        if scenario == "id_only":
            assert not any(row["kind"] == "model_response_acknowledged"
                           and row["payload"]["invocation"] == receipt["invocation"].split(":retry:")[0]
                           for row in journal)
    else:
        assert not received
    [audit] = [row for row in events(result, "diagnosis_stopped")[0]["verification_reports"]
               if row["report_ref"] == seen["ref"]]
    assert audit["delivered"] is positive
    assert not audit["adopted_in_revise"] and not audit["adopted_in_response"]
