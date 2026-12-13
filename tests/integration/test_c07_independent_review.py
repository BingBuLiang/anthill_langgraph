"""C07: a second HVA's signature is not a review of current counterevidence."""

import json

from native_tool_fixture import stored_material
import pytest
from test_p4_a_1_vertical_slices import inspect_stdout
from test_runtime_p01 import CONFIG, SCOPING, completion, run_case, tools_reply

from anthill.workbench.projection import material_ranges
from anthill.communication.delivery import project_report_audit_events
from anthill.case.records import CaseStatus
from anthill.host.resources import BudgetResource

ACTIVE_DENY = "route-map FROM-ISP deny 5"
BACKUP_PERMIT = "route-map FROM-ISP-BACKUP permit 5"
TWO_PEER_CONFIG = CONFIG.replace(
    " neighbor 192.0.2.6 route-map FROM-ISP in\n",
    " neighbor 192.0.2.6 route-map FROM-ISP in\n"
    " neighbor 192.0.2.7 route-map FROM-ISP-BACKUP in\n",
) + f"{BACKUP_PERMIT}\n match ip address prefix-list P\n"
MECHANISM = "The inbound policy of the active CE peer denies the target route."
QUESTIONS = (
    "Challenge the inbound denial mechanism against the alternate peer's import policy.",
    "Check the active peer's import policy and address the contrary report.",
)
REFUTATION = "The backup peer's import policy permits the target prefix."
REFUTATION_LIMIT = "The backup configuration does not establish the effective active peer."
UNAVAILABLE_REPORT = "REPORT:ffffffffffffffffffffffff"


@pytest.mark.parametrize("review", ["explicit", "omitted", "unknown_then_corrected"])
async def test_current_refutation_requires_review_on_real_sdk_wire(tmp_path, monkeypatch, review):
    """Only reference-bearing, independently grounded review can clear the contest."""
    gda_wires = []
    hva_wires = [[], []]
    receipt_refs = {}
    provider_errors = []
    refs = {}

    def look(phrase):
        request = inspect_stdout(refs["observation"], phrase)["request"]
        return tools_reply("look", {"request": request})

    def choose_window(payload, phrase):
        return next(
            (row for row in material_ranges(payload)
             if row["ref"] == refs["observation"] and phrase in row["text"]),
            None,
        )

    def verify(hypothesis, index):
        return tools_reply("verify", {
            "coverage": "full_mechanism",
            "purpose": ("challenge", "confirm")[index],
            "target_hypotheses": [hypothesis],
            "focus_devices": ["CE"],
            "question": QUESTIONS[index],
            "rationale": "Compare the actual active peer with the alternative permit path.",
        })

    def reply(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            index = QUESTIONS.index(payload["goal"]["question"])
            hva_wires[index].append(payload)
            prior = payload["context"].get("prior_verification_reports", [])
            if index == 0:
                assert not prior
            else:
                [counter] = prior
                assert counter["report_ref"] == refs["counter"]
                assert counter["status"] == "REFUTED"
                assert counter["target_version"] == 1
                assert counter["rationale"] == REFUTATION
                assert counter["unresolved"] == [REFUTATION_LIMIT]
            phrase = (BACKUP_PERMIT, ACTIVE_DENY)[index]
            window = choose_window(payload, phrase)
            if not window:
                return look(phrase)
            receipt = window["source_ref"]
            receipt_refs[index] = receipt
            if index == 0:
                return tools_reply("report", {
                    "status": "REFUTED",
                    "basis_refs": [receipt],
                    "rationale": REFUTATION,
                    "unresolved": [REFUTATION_LIMIT],
                })
            reviewed = [] if review == "omitted" else [refs["counter"]]
            if review == "unknown_then_corrected" and len(hva_wires[index]) == 2:
                reviewed = [UNAVAILABLE_REPORT]
            return tools_reply("report", {
                "status": "SUPPORTED",
                "basis_refs": [receipt],
                "reviewed_report_refs": reviewed,
                "rationale": (
                    "The alternate peer permits the prefix, but the active peer binds FROM-ISP "
                    "inbound; its deny sequence matches P."
                ),
                "unresolved": ["Configuration verifies the mechanism, not the failover timestamp."],
            })

        gda_wires.append(payload)
        turn = len(gda_wires)
        if turn == 1:
            return tools_reply("observe", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Read the peer import policies.",
            })
        if turn == 2:
            window = next(
                row for row in material_ranges(payload) if ACTIVE_DENY in row["text"]
            )
            refs["observation"] = window["ref"]
            return look(ACTIVE_DENY)
        if turn == 3:
            window = choose_window(payload, ACTIVE_DENY)
            assert window
            refs["anchor"] = window["evidence_ref"]
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": MECHANISM, "rationale": "The inbound policy binds the deny entry.",
                "fault_targets": ["CE"],
            }]})

        [hypothesis] = payload["context_pack"]["epistemic_state"]["hypotheses"]
        assert hypothesis.get("mechanism_version", 1) == 1
        hypothesis_ref = hypothesis["version_ref"]
        if turn == 4:
            refs["subject"] = hypothesis["ref"]
            return verify(hypothesis_ref, 0)
        if turn == 5:
            feedback = payload["feedback"]
            assert feedback["status"] == "REFUTED" and feedback["rationale"] == REFUTATION
            assert feedback["unresolved"] == [REFUTATION_LIMIT]
            refs["counter"] = feedback["report_ref"]
            return verify(hypothesis_ref, 1)
        if turn == 6:
            feedback = payload["feedback"]
            assert feedback["status"] == "SUPPORTED"
            refs["support"] = feedback["report_ref"]
            return tools_reply("respond", {
                "decision": "complete",
                "summary": MECHANISM,
                "selected": [{
                    "hypothesis": hypothesis_ref, "reports": [refs["support"]],
                    "anchor": {
                        "device": "CE", "object": "FROM-ISP", "entry": ACTIVE_DENY,
                        "fault_kind": "INCORRECT",
                        "evidence": refs["anchor"],
                    },
                }],
                "basis": [refs["anchor"]],
                "explained_symptoms": ["The matching prefix is denied before route selection."],
            })
        assert turn == 7 and review == "omitted"
        assert payload["admission_feedback"]["code"] == "RCA_CONTESTED_MECHANISM"
        return tools_reply("respond", {
            "decision": "abstain", "summary": "The independent assessments remain contested.",
        })

    def provider(request):
        try:
            return reply(request)
        except Exception as exc:
            # The SDK may retry HTTP handler errors; surface the first broken assertion.
            provider_errors.append(exc)
            raise

    result, store = await run_case(
        tmp_path, monkeypatch, provider, config=TWO_PEER_CONFIG,
    )
    if provider_errors:
        raise provider_errors[0]

    with store.transaction(write=False) as tx:
        case = tx.get(result.case_id)
        journal = tx.diagnosis_events(result.case_id)
        saved = project_report_audit_events(tx, result.case_id, journal)
        observations = tx.observations(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")

    def events(kind):
        return [event["payload"] for event in saved if event["kind"] == kind]

    assert len(observations) == 1
    index = stored_material(store, result.case_id)
    assert observations[0].observation_id == index[refs["observation"]]
    assert budget.used[BudgetResource.NETWORK_READ] == 1
    assert budget.used[BudgetResource.LLM_CALL] == (11 if review == "explicit" else 12)
    assert case.diagnosis_result == result.diagnosis_result
    assert len(events("verification_started")) == 2
    states = [row for row in events("verification_report") if row.get("report_ref")]
    assert len(states) == 2
    counter, support = states
    assert counter["conclusion"] == "REFUTED" and support["conclusion"] == "SUPPORTED"
    assert [row["target_ref"] for row in states] == [refs["subject"]] * 2
    assert [row["target_version"] for row in states] == [1, 1]
    assert [row["coverage"] for row in states] == ["FULL_MECHANISM"] * 2
    assert len({row["assignment_ref"] for row in states}) == 2
    assert [row["basis_refs"] for row in states] == [[index[receipt_refs[0]]], [index[receipt_refs[1]]]]
    assert receipt_refs[0] != receipt_refs[1]
    delivered_receipts = {
        (row["actor"], f"receipt:{row['receipt_id']}")
        for row in events("evidence_window_delivered")
    }
    for row in states:
        [basis] = row["basis_refs"]
        assert (row["assignment_ref"], basis) in delivered_receipts
    assert [row["report_ref"] for row in events("verification_report_delivered")] == [
        refs["counter"], refs["support"],
    ]
    assert support.get("reviewed_report_refs", []) == (
        [] if review == "omitted" else [refs["counter"]]
    )
    assert [len(gda_wires), *(len(wires) for wires in hva_wires)] == {
        "explicit": [6, 2, 2], "omitted": [7, 2, 2], "unknown_then_corrected": [6, 2, 3],
    }[review]

    if review == "omitted":
        assert result.status is CaseStatus.ABSTAINED
        assert result.diagnostic_decision == "abstain"
        [declined] = events("diagnosis_turn_rejected")
        assert declined["admission_issue"]["code"] == "RCA_CONTESTED_MECHANISM"
    else:
        assert result.status is CaseStatus.COMPLETED
        assert result.diagnostic_decision == "complete"
        assert not events("diagnosis_turn_rejected")

    if review == "unknown_then_corrected":
        assert "REPORT_NOT_DELIVERED" in json.dumps(hva_wires[1][-1])
        assert UNAVAILABLE_REPORT not in json.dumps(states)
        [rejected] = [
            row for row in events("verification_action_result")
            if "REPORT_NOT_DELIVERED" in row.get("reason_codes", ())
        ]
        assert rejected["outcome"] == "REJECTED"
