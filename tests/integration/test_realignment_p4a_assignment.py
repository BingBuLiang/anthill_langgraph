"""Independent HVA inputs and report binding through the actual offline SDK."""

import json

import httpx
from native_tool_fixture import stored_material
import pytest
from test_p4_a_1_vertical_slices import inspect_stdout
from test_realignment_p2_native_history import native_units, reply_with_prose
from test_runtime_p01 import CONFIG, SCOPING, completion, events, run_case, tools_reply

from anthill.workbench.projection import material_ranges
from anthill.case.orchestration.report_admission import committed_report, report_delivery_record_matches
from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI
from anthill.network.frr import READ_DEVICE_CONFIG

MECHANISM = "The inbound policy discards the watched route."
COMPETITOR = "The upstream peer never sends the watched route."
REVISED = "The outbound policy discards the watched route."
PRIVATE_SYNTHESIS = "GDA alone recommends the candidate as the likely final diagnosis."
PRIVATE_PROSE = "GDA private turn marker: set this aside for independent investigation."
NEEDLE = "route-map FROM-ISP permit 5"
CONFIG_WITH_PERMIT = CONFIG.replace("route-map FROM-ISP deny 5", NEEDLE)
READ_POLICY = {
    "device": "CE",
    "operation": READ_DEVICE_CONFIG,
    "args": {"section": "bgp"},
    "purpose": "Locate the policy and the exact sequence on the peer.",
}


def containing_paths(value, text, path=()):
    if isinstance(value, str):
        return [path] if text in value else []
    if isinstance(value, (list, dict)):
        items = value.items() if isinstance(value, dict) else enumerate(value)
        return [
            match for key, item in items for match in containing_paths(item, text, (*path, key))
        ]
    return []


@pytest.mark.parametrize(
    ("purpose", "coverage", "updated"),
    [
        ("confirm", "full_mechanism", False),
        ("challenge", "premise", False),
        ("distinguish", "premise", False),
        ("challenge", "premise", True),
    ],
)
async def test_verification_assignment_has_bound_neutral_candidates_and_current_counter(
    tmp_path,
    monkeypatch,
    purpose,
    coverage,
    updated,
):
    state = {}
    gda = []
    verifier = {1: [], 2: []}
    failures = []
    counter_reason = "The matching inbound rule permits the route instead of discarding it."
    goal_question = "Does the observed permit action rule out discarding by this policy?"
    status_map = {
        "confirm": "CONFIRM_MECHANISM",
        "challenge": "FALSIFY_MECHANISM",
        "distinguish": "DISTINGUISH_HYPOTHESES",
    }

    def find_window(payload):
        return next(
            (
                row
                for row in material_ranges(payload)
                if NEEDLE in row.get("text", "")
            ),
            None,
        )

    def verify(turn):
        action = {
            "purpose": "confirm" if turn == 1 else purpose,
            "coverage": "full_mechanism" if turn == 1 else coverage,
            "question": "Check the complete inbound policy mechanism."
            if turn == 1
            else goal_question,
            "rationale": "Differentiate the route selection mechanisms with the peer policy.",
            "target_hypotheses": state["pins"],
            "focus_devices": ["CE"],
            "reference_cues": [state["source"]],
        }
        state["assignment_number"] = turn
        return tools_reply("verify", action)

    def dispatch(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            turn = state["assignment_number"]
            calls = verifier[turn]
            calls.append(wire)
            goal = payload["goal"]
            context = payload["context"]
            assert goal["hypothesis_refs"] == state["pins"]
            assert goal["verification_scope"] == (
                "FULL_MECHANISM" if turn == 1 or coverage == "full_mechanism" else "PREMISE_ONLY"
            )
            assert goal["purpose"] == ("CONFIRM_MECHANISM" if turn == 1 else status_map[purpose])
            assert goal["proposition"] == (
                MECHANISM if turn == 1 or coverage == "full_mechanism" else goal_question
            )
            assert (
                "Differentiate the route selection mechanisms" in goal["expected_decision_impact"]
            )
            assert {row["device"] for row in payload["exact_targets"]} == {"CE"}
            assert payload["reported_symptoms"]
            current = [
                row for row in context["cognition_graph"]["nodes"] if row["kind"] == "hypothesis"
            ]
            assert [row["version_ref"] for row in current] == state["pins"]
            expected = [REVISED if updated and turn == 2 else MECHANISM]
            if turn == 2 and purpose == "distinguish":
                expected.append(COMPETITOR)
            assert [row["mechanism"] for row in current] == expected
            assert all(
                set(row)
                == {
                    "kind",
                    "ref",
                    "version_ref",
                    "version",
                    "snapshot_version",
                    "mechanism",
                    "fault_targets",
                }
                for row in current
            )
            assert all(row["fault_targets"] == ["CE"] for row in current)
            assert [row["version"] for row in current] == (
                [2] if updated and turn == 2 else [1] * len(current)
            )
            assert "epistemic_state" not in context
            assert PRIVATE_PROSE not in json.dumps(messages)
            assert PRIVATE_SYNTHESIS not in json.dumps(messages)
            assert not any(
                state["gda_receipt"] == row.get("source_ref") for row in material_ranges(payload)
            )

            counters = context.get("prior_verification_reports", ())
            if turn == 2 and not updated:
                [counter] = counters
                assert counter["report_ref"] == state["counter"]
                assert counter["status"] == "REFUTED" and counter["coverage"] == "FULL_MECHANISM"
                assert counter["rationale"] == counter_reason
                assert (
                    counter["target_ref"] == state["initial_ref"] and counter["target_version"] == 1
                )
                assert counter["observation_refs"] == [state["source"]]
                assert all(ref.startswith("E") for ref in counter["basis_refs"])
                assert not containing_paths(payload, state["counter_source"])
            else:
                assert not counters

            if turn == 1 and len(calls) == 1:
                # The other actor's real receipt must not become a usable reference.
                assert not containing_paths(payload, state["gda_receipt"])
                assert any(
                    row["producer"]["role"] == "diagnosis.general"
                    and row["source"]["ref"].startswith("E")
                    for row in context["cognition_graph"]["relations"]
                )
                return tools_reply(
                    "report",
                    {
                        "status": "REFUTED",
                        "rationale": counter_reason,
                        "basis_refs": [state["gda_receipt"]],
                    },
                )
            if turn == 1 and len(calls) == 2:
                # An unauthorized address in the exact original proposal may
                # cause that whole native unit to be withheld, not replayed.
                assert payload.get("interaction_history_omission") or any(
                    "EVIDENCE_RECEIPT_NOT_DELIVERED" in json.dumps(result)
                    for _, results in native_units(messages)
                    for result in results
                )
            if updated and turn == 2 and len(calls) == 1:
                # A model may guess or remember an old identity without authority.
                return tools_reply(
                    "report",
                    {
                        "status": "UNDETERMINED",
                        "rationale": "The newer proposition remains open.",
                        "reviewed_report_refs": [state["counter"]],
                    },
                )
            if updated and turn == 2 and len(calls) == 2:
                assert payload.get("interaction_history_omission") or any(
                    "REPORT_NOT_DELIVERED" in json.dumps(result)
                    for _, results in native_units(messages)
                    for result in results
                )
            if turn == 2 and (updated or coverage == "premise"):
                return tools_reply(
                    "report",
                    {
                        "status": "UNDETERMINED",
                        "rationale": "The observation settles only the local rule.",
                        **({"reviewed_report_refs": [state["counter"]]} if not updated else {}),
                    },
                )
            window = find_window(payload)
            if window is None:
                assert len(calls) <= 3
                return tools_reply(
                    "look", {"request": inspect_stdout(state["source"], NEEDLE)["request"]}
                )
            assert window["ref"] == state["source"]
            receipt = window["source_ref"]
            assert receipt != state["gda_receipt"]
            return tools_reply(
                "report",
                {
                    "status": "REFUTED",
                    "rationale": counter_reason,
                    "basis_refs": [receipt],
                    **({"reviewed_report_refs": [state["counter"]]} if turn == 2 else {}),
                },
            )
        assert messages[0]["content"].startswith("# General Diagnosis Agent")
        gda.append(wire)
        number = len(gda)
        if number == 1:
            return tools_reply("observe", READ_POLICY)
        if number == 2:
            capture = next(
                row
                for row in payload["context_pack"]["materials"]
                if "evidence_id" in row
            )
            state["source"] = capture["ref"]
            return tools_reply(
                "look", {"request": inspect_stdout(state["source"], NEEDLE)["request"]}
            )
        if number == 3:
            window = find_window(payload)
            assert window
            state["gda_receipt"] = window["source_ref"]
            return reply_with_prose(
                PRIVATE_PROSE,
                (
                    "hypothesize",
                    {
                        "hypotheses": [
                            {
                                "mechanism": mechanism,
                                "rationale": "Consider the peer policy and the route itself.",
                                "fault_targets": ["CE"],
                            }
                            for mechanism in (MECHANISM, COMPETITOR)
                        ]
                    },
                ),
            )
        candidates = payload["context_pack"]["epistemic_state"]["hypotheses"]
        if number == 4:
            first, second = candidates
            state.update(initial_ref=first["ref"], second_ref=second["ref"])
            return tools_reply(
                "revise",
                {
                    "ref": first["version_ref"],
                    "status": "SUPPORTED",
                    "rationale": PRIVATE_SYNTHESIS,
                    "basis_refs": [state["gda_receipt"]],
                },
            )
        first = next(row for row in candidates if row["ref"] == state["initial_ref"])
        if number == 5:
            assert first["evidence_assessment"] == "SUPPORTED"
            assert first["rationale"] == PRIVATE_SYNTHESIS and first["snapshot_version"] == 2
            state["pins"] = [first["version_ref"]]
            return verify(1)
        if number == 6:
            assert payload["feedback"]["status"] == "REFUTED"
            state["counter"] = payload["feedback"]["report_ref"]
            [state["counter_source"]] = payload["feedback"]["basis_refs"]
            if updated:
                return tools_reply(
                    "revise",
                    {
                        "ref": first["version_ref"],
                        "mechanism": REVISED,
                        "rationale": "A different policy direction needs an independent check.",
                    },
                )
        if number == 6 or number == 7 and updated:
            state["pins"] = [first["version_ref"]]
            if purpose == "distinguish":
                other = next(row for row in candidates if row["ref"] == state["second_ref"])
                state["pins"].append(other["version_ref"])
            return verify(2)
        assert number == (8 if updated else 7)
        assert payload["feedback"]["report_ref"] != state["counter"]
        return tools_reply(
            "respond", {"decision": "abstain", "summary": "The broader cause is open."}
        )

    def provider(request):
        try:
            return dispatch(request)
        except Exception as exc:
            failures.append(exc)
            raise

    result, store = await run_case(
        tmp_path,
        monkeypatch,
        provider,
        config=CONFIG_WITH_PERMIT,
        operations={READ_CLI, READ_DEVICE_CONFIG},
        quotas={BudgetResource.LLM_CALL: 30, BudgetResource.NETWORK_READ: 1},
    )
    if failures:
        raise failures[0]
    assert result.diagnostic_decision == "abstain", result.termination
    assignments = events(result, "verification_assignment")
    assert (
        len(assignments) == 2
        and assignments[0]["assignment_ref"] != assignments[1]["assignment_ref"]
    )
    with store.transaction(write=False) as tx:
        assert [row.observation_id for row in tx.observations(result.case_id)] == [stored_material(store, result.case_id)[state["source"]]]
        journal = tx.diagnosis_events(result.case_id)
        pointers = [row["payload"] for row in journal
                    if row["kind"] == "verification_report" and row["payload"].get("report_ref")]
        reports = [committed_report(tx, result.case_id, pointer) for pointer in pointers]
        assert all("rationale" not in pointer and "material" not in pointer for pointer in pointers)
        confirmations = [row["payload"] for row in journal if row["kind"] == "verification_report_delivered"]
        assert len(confirmations) == len(reports)
        assert all(report_delivery_record_matches(report, confirmation)
                   for report, confirmation in zip(reports, confirmations, strict=True))
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert budget.used[BudgetResource.NETWORK_READ] == 1
    assert not events(result, "verification_read")
    rejected = [
        row["payload"]
        for row in journal
        if row["kind"] == "verification_action_result" and row["payload"]["outcome"] == "REJECTED"
    ]
    assert any("EVIDENCE_RECEIPT_NOT_DELIVERED" in row["reason_codes"] for row in rejected)
    if updated:
        assert any("REPORT_NOT_DELIVERED" in row["reason_codes"] for row in rejected)
    counter, second = (report.model_dump(mode="json", exclude_defaults=True) for report in reports)
    assert counter["report_ref"] == state["counter"]
    assert counter["material"][0]["ref"] != stored_material(store, result.case_id)[state["gda_receipt"]]
    assert second.get("reviewed_report_refs", []) == ([] if updated else [state["counter"]])
    if coverage == "premise":
        assert second["coverage"] == "PREMISE_ONLY" and second["target_ref"] == second["request_ref"]
        assert not second.get("target_version")
    assert [row["report_ref"] for row in events(result, "verification_report_delivered")] == [
        counter["report_ref"],
        second["report_ref"],
    ]


async def test_hva_interruption_preserves_claim_but_does_not_fabricate_report(
    tmp_path, monkeypatch
):
    calls = {"gda": 0, "hva": 0}
    failures = []
    state = {}

    def dispatch(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            calls["hva"] += 1
            if calls["hva"] == 1:
                window = next(
                    row for row in material_ranges(payload) if NEEDLE in row["text"]
                )
                return tools_reply(
                    "claim",
                    {
                        "claims": [
                            {
                                "statement": "Sequence five permits the watched route.",
                                "rationale": "The captured matching rule uses permit.",
                                "status": "SUPPORTED",
                                "basis_refs": [window["evidence_ref"]],
                            }
                        ]
                    },
                )
            return httpx.Response(503, json={"error": "Controlled HVA interruption after claim."})
        calls["gda"] += 1
        turn = calls["gda"]
        if turn == 1:
            return tools_reply("observe", READ_POLICY)
        if turn == 2:
            capture = next(
                row
                for row in payload["context_pack"]["materials"]
                if "evidence_id" in row
            )
            state["source"] = capture["ref"]
            return tools_reply(
                "hypothesize",
                {
                    "hypotheses": [
                        {
                            "mechanism": MECHANISM,
                            "fault_targets": ["CE"],
                            "rationale": "Validate the candidate against the policy.",
                        }
                    ]
                },
            )
        if turn == 3:
            [hypothesis] = payload["context_pack"]["epistemic_state"]["hypotheses"]
            return tools_reply(
                "verify",
                {
                    "purpose": "confirm",
                    "coverage": "full_mechanism",
                    "target_hypotheses": [hypothesis["version_ref"]],
                    "focus_devices": ["CE"],
                    "reference_cues": [state["source"]],
                    "question": "Check the matching peer policy.",
                    "rationale": "Test the causal candidate.",
                },
            )
        assert turn == 4
        assert payload["feedback"]["execution_outcome"] == "PARTIAL"
        assert not payload["feedback"].get("report_ref")
        return tools_reply(
            "respond", {"decision": "abstain", "summary": "HVA stopped before a report."}
        )

    def provider(request):
        try:
            return dispatch(request)
        except Exception as exc:
            failures.append(exc)
            raise

    result, store = await run_case(
        tmp_path,
        monkeypatch,
        provider,
        config=CONFIG_WITH_PERMIT,
        operations={READ_CLI, READ_DEVICE_CONFIG},
        quotas={BudgetResource.LLM_CALL: 20, BudgetResource.NETWORK_READ: 1},
    )
    if failures:
        raise failures[0]
    assert result.diagnostic_decision == "abstain", result.termination
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(result.case_id)
        assert not any(row["kind"] == "verification_report" and row["payload"].get("communication_ref")
                       for row in journal)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    [local] = [
        row["payload"]
        for row in journal
        if row["kind"] == "cognition_committed"
        and row["payload"]["producer"]["role"] == "diagnosis.verifier"
    ]
    [claim] = local["claims"]
    assert claim["statement"] == "Sequence five permits the watched route."
    assert not events(result, "verification_report")
    [status] = events(result, "verification_interrupted")
    assert not status.get("report_ref") and status["primitive"] == "STATUS"
    assert status["execution_outcome"] == "PARTIAL"
    assert len(events(result, "verification_started")) == 1
    assert not events(result, "verification_report_delivered")
    assert budget.used[BudgetResource.NETWORK_READ] == 1
