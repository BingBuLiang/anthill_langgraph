"""A verifier can delegate twice without advancing the Case revision."""

import json
from collections import defaultdict

import test_runtime_p01 as runtime_fixture
from test_p3_s5_verification import working_windows
from test_r1_multihop_integration import COMMAND, SEED, TRANSIT, _checked_wire, _environment, _observe
from test_realignment_p2_native_history import (
    ABSTAIN, SEED_RAW, _user_field, native_units, records_on_disk, reply_with_prose,
)
from test_runtime_p01 import events, run_case, tools_reply

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI


async def test_two_hva_delegations_at_same_case_revision_use_separate_actors(tmp_path, monkeypatch):
    device = TRANSIT[0]
    captures = {SEED: SEED_RAW, device: "The authorized interface is up.\n"}
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment(captures))
    wires = defaultdict(list)
    markers = ("First child deliberation about local structure.",
               "Second child deliberation about local structure.")
    objectives = ("Which local endpoint is visible?", "What can be said about the local path?")

    def provider(messages, payload):
        role = messages[0]["content"].splitlines()[0]
        if role == "# Scoping Agent":
            if _user_field(messages, payload, "mode") == "INITIAL_SCOPE":
                own = wires["initial"]
                own.append(messages)
                if len(own) == 1:
                    return tools_reply(*_observe(SEED))
            else:
                objective = payload["scoping_request"]["question"]
                index = objectives.index(objective)
                own = wires[objective]
                own.append(messages)
                if len(own) == 1:
                    assert native_units(messages) == []
                    return reply_with_prose(markers[index], ("learn", {
                        "query": "unavailable-bounded-synthetic-reference",
                    }))
                [(proposal, results)] = native_units(messages)
                assert proposal["content"] == markers[index]
                assert [call["id"] for call in proposal["tool_calls"]] == ["call-0"]
                assert len(results) == 1
                assert markers[1 - index] not in json.dumps(messages)
                return tools_reply("report", {
                    "answer_status": "UNANSWERED",
                    "unresolved_premises": [{"premise": "The larger path is still unresolved.",
                                             "impact_on_diagnosis": "A path cannot yet be established."}],
                })
            return tools_reply("handoff", {"handoff_readiness": "PARTIAL"})

        if role == "# Hypothesis Verification Agent":
            own = wires["hva"]
            own.append(messages)
            assert not any(marker in json.dumps(messages) for marker in markers)
            if len(own) in {1, 2}:
                return tools_reply("request_discovery", {
                    "question": objectives[len(own) - 1],
                    "purpose": "Investigate a currently unresolved structural dependency.",
                    "focus_devices": [device],
                })
            if len(own) == 3:
                return tools_reply(*_observe(device))
            window = next(row for row in working_windows(payload, COMMAND) if row["device"] == device)
            return tools_reply("report", {
                "status": "PROVISIONAL", "basis_refs": [window["evidence_ref"]],
                "rationale": "The authorized observation establishes only the local interface state.",
                "unresolved": ["Whether the wider path carries traffic."],
            })

        assert role == "# General Diagnosis Agent"
        own = wires["gda"]
        own.append(messages)
        assert not any(marker in json.dumps(messages) for marker in markers)
        if len(own) == 1:
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": "An unavailable transit link could explain the symptom.",
                "rationale": "Check the authorized link independently.", "fault_targets": [device],
            }]})
        if len(own) == 2:
            [hypothesis] = payload["context_pack"]["epistemic_state"]["hypotheses"]
            return tools_reply("verify", {
                "question": "Does the observation establish the link failure mechanism?",
                "rationale": "Resolve the local condition before inferring a broader mechanism.",
                "coverage": "full_mechanism", "purpose": "confirm",
                "target_hypotheses": [hypothesis["version_ref"]], "focus_devices": [device],
            })
        return tools_reply("respond", ABSTAIN)

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path, monkeypatch, dispatch, devices=tuple(captures), operations={READ_CLI},
        question="SEED_CLIENT cannot reach the service.",
        scoping_limits=ScopingLimits(max_reads=2, max_calls=4, case_reserve=()),
        quotas={BudgetResource.LLM_CALL: 36, BudgetResource.EVIDENCE_ACCESS: 30},
        first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain", result.termination
    assert [len(wires[key]) for key in objectives] == [2, 2]
    [first, second] = [row for row in events(result, "scoping_started") if row["parent_assignment_ref"]]
    assert first["case_revision"] == second["case_revision"]
    assert first["parent_assignment_ref"] == second["parent_assignment_ref"]
    assert first["delegation_id"] != second["delegation_id"]
    records = [item for _, _, item in records_on_disk(tmp_path / "p01.db")]
    for marker, started in zip(markers, (first, second), strict=True):
        [record] = [item for item in records if item["kind"] == "assistant_received"
                    and item["payload"].get("content") == marker]
        assert record["binding"]["actor"] == "diagnosis.scoping:" + started["delegation_id"]
        [sent] = [item for item in records if item["kind"] == "tools_sent"
                  and item["binding"]["invocation"] == record["binding"]["invocation"]]
        assert sent["payload"]["messages"][0]["tool_call_id"] == "call-0"
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 2
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == 2
