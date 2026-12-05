"""P3-A checks through the production SDK, Host, and SQLite with synthetic responses."""

import json

import httpx
import pytest
from test_p4_a_1_vertical_slices import CE_IF_OUT
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply
from test_runtime_p2a import CLI, HYPOTHESIS, verification_report

from anthill.contracts.enums import BudgetResource, CaseStatus


def _request(request):
    wire = json.loads(request.content)
    messages = wire["messages"]
    payload = json.loads(messages[-1]["content"])
    receipts = [json.loads(message["content"]) for message in messages if message["role"] == "tool"]
    verifier = messages[0]["content"].startswith("# Hypothesis Verification Agent")
    return wire, payload, receipts, verifier


def _goal(hypothesis, question=None):
    return {
        "goal": {
            "mode": "premise",
            "question": "Does the selected interface satisfy the local condition?",
            "related_hypotheses": [hypothesis],
        },
        "targets": [{"device": "CE", "interface": "eth1"}],
        "cli_reads": [{"device": "CE", "command": CLI["command"]}],
        **({"question_ref": question} if question is not None else {}),
    }


def _read(observation_id):
    return {"operation": "read", "observation_ids": [observation_id],
            "stream": "stdout", "byte_range": [0, 24]}


async def test_reasoning_receipt_and_question_link_survive_dispatch_and_reuse(tmp_path, monkeypatch):
    general = verifier = 0
    refs = {}

    def provider(request):
        nonlocal general, verifier
        wire, payload, receipts, is_verifier = _request(request)
        if "tools" not in wire:
            return completion(content=SCOPING)
        if is_verifier:
            verifier += 1
            if verifier == 1:
                return tools_reply("read_cli", {"request": CLI})
            if verifier == 2:
                [source] = payload["context"]["observation_summary"]
                return tools_reply("inspect_evidence", {"request": _read(source["observation_id"])})
            [window] = payload["evidence_working_set"]
            return verification_report(payload, window, "PROVISIONAL", "The interface is visible.")

        general += 1
        if general == 1:
            return tools_reply("read_cli", {"request": {**CLI, "hypothesis_refs": ["local:h"]}})
        if general == 2:
            [receipt] = receipts
            assert receipt["code"] == "DIAGNOSIS_READ_UNKNOWN_HYPOTHESIS"
            assert receipt["issue"]["field_path"] == "hypothesis_refs"
            assert receipt["issue"]["can_omit_hypothesis_refs"] and not receipt["executed"]
            return tools_reply("read_cli", {"request": CLI})
        if general == 3:
            return tools_reply("submit_reasoning_update", {
                "hypotheses": [HYPOTHESIS],
                "questions": [{
                    "ref": "local:q", "question": "Which interface properties can be established?",
                    "hypothesis_refs": ["local:h"],
                }],
            })
        if general == 4:
            [receipt] = receipts
            refs.update(receipt["local_refs"])
            decision = payload["decision_input"]
            assert receipt["capability_change"] == decision["action_availability"]
            assert receipt["changed"] and refs["local:q"].startswith("question:")
            assert decision["investigation_focus"]["open_question_refs"] == [refs["local:q"]]
            assert "read_cli" not in payload["available_tools"]
            return tools_reply("verify_open", _goal(refs["local:h"], refs["local:h"]))
        if general == 5:
            assert receipts[0]["code"] == "UNKNOWN_VERIFICATION_QUESTION"
            return tools_reply("verify_open", _goal(refs["local:h"], refs["local:q"]))
        assert "read_cli" in payload["available_tools"]
        assert payload["decision_input"]["investigation_focus"]["open_question_refs"] == [refs["local:q"]]
        if general == 6:
            assert payload["feedback"]["agent_assessment"]["status"] == "PROVISIONAL"
            return tools_reply("verify_open", _goal(refs["local:h"], refs["local:q"]))
        assert payload["feedback"]["reused_goal_ref"] == payload["feedback"]["goal_id"]
        assert receipts[0]["status"] == "REUSED" and not receipts[0]["executed"]
        return tools_reply("abstain", {"reason": "The full mechanism remains unresolved."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, operations={"READ_CLI"},
        quotas={BudgetResource.LLM_CALL: 16}, first_action_batch=True,
    )
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-8:]
    assert (general, verifier) == (7, 3)
    [assignment] = events(result, "verification_assignment")
    assert assignment["goal"]["critical_unknown_refs"] == [refs["local:q"]]
    assert len(events(result, "verification_assessment_feedback_reused")) == 1
    with store.transaction(write=False) as tx:
        observations = tx.observations(result.case_id)
    assert len([row for row in observations if row.request and row.request.task_ref is None]) == 1
    assert not any(row["outcome"] == "REUSED_ASSESSMENT_FEEDBACK" and row["changes"]
                   for row in events(result, "diagnosis_progress"))


@pytest.mark.parametrize("valid_report", [True, False])
async def test_no_progress_allows_one_replan_and_preserves_an_honest_close(
    tmp_path, monkeypatch, valid_report,
):
    general = verifier = 0
    inventory = {"request": {"operation": "list_observations"}}

    def provider(request):
        nonlocal general, verifier
        wire, payload, _, is_verifier = _request(request)
        if "tools" not in wire:
            return completion(content=SCOPING)
        if is_verifier:
            verifier += 1
            return tools_reply("report", {"summary": "The proposed local property remains unknown."})
        general += 1
        if general == 1:
            return tools_reply("read_cli", {"request": CLI})
        if general == 2:
            return tools_reply("submit_reasoning_update", {"hypotheses": [
                HYPOTHESIS | {"unknowns": ["The interface role is unverified."]},
            ]})
        [hypothesis] = payload["committed_hypothesis_refs"]
        if payload.get("replanning"):
            assert general == 6
            assert payload["decision_input"]["investigation_progress"]["consecutive_no_progress"] == 3
            assert "read_cli" not in payload["available_tools"]
            return (tools_reply("verify_open", _goal(hypothesis)) if valid_report else
                    tools_reply("inspect_evidence", inventory))
        if payload["final_turn"]:
            assert payload["required_stop"] == "NO_PROGRESS"
            assert "evidence_working_set" not in payload
            [abstain] = wire["tools"]
            assert "blocking_unknown_refs" not in abstain["function"]["parameters"]["properties"]
            return tools_reply("abstain", {"reason": "The full mechanism is still tentative.",
                                           "blocking_unknown_refs": [hypothesis]})
        if valid_report and general == 7:
            assert payload["feedback"]["agent_reported"]
            assert "read_cli" in payload["available_tools"]
        return tools_reply("inspect_evidence", inventory)

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, operations={"READ_CLI"},
        quotas={BudgetResource.LLM_CALL: 18}, first_action_batch=True,
    )
    assert result.status is CaseStatus.ABSTAINED, events(result, "diagnosis_stopped")
    [replan] = events(result, "diagnosis_replanning")
    assert replan["consecutive_no_progress"] == 3
    [stop] = events(result, "diagnosis_stopped")
    assert stop["terminal_action"] is None and stop["system_stop_code"] == "NO_PROGRESS"
    assert stop["interaction_error"] == "UNKNOWN_BLOCKING_PRECONDITION"
    assert stop["partial_diagnosis"]["candidate_hypotheses"]
    assert list(stop["partial_diagnosis"]["unresolved_candidate_preconditions"].values()) == [
        ["The interface role is unverified."],
    ]
    assert result.diagnosis_result is None
    handoffs = [
        row for row in events(result, "diagnosis_progress")
        if "FIRST_VERIFICATION_HANDOFF" in row["changes"]
    ]
    assert verifier == len(handoffs) == int(valid_report)


async def test_sdk_projects_budget_after_raw_delivery_and_keeps_metadata_tools(tmp_path, monkeypatch):
    general = 0

    def provider(request):
        nonlocal general
        wire, payload, _, _ = _request(request)
        if "tools" not in wire:
            return completion(content=SCOPING)
        general += 1
        if general == 1:
            return tools_reply("read_cli", {"request": CLI})
        pack = payload["context_pack"]
        [source] = pack["observation_summary"]
        if general == 2:
            assert pack["remaining_budget"]["MODEL_RAW_BYTES"] == 24
            return tools_reply("inspect_evidence", {"request": _read(source["observation_id"])})
        if general == 3:
            assert payload["remaining_after_planned_dispatch"]["MODEL_RAW_BYTES"] == 0
            assert not pack["evidence_access_options"]["raw_window_available_after_dispatch"]
            assert {"inspect_evidence", "query_topology", "submit_reasoning_update", "abstain"} <= set(
                payload["available_tools"],
            )
            feedback = pack["evidence_access_feedback"]
            assert feedback["next_delivery"] == "PENDING_REQUEST_CONFIRMATION"
            assert feedback["new_confirmed_coverage_bytes"] == 0
            assert feedback["ranges_in_this_request"] == [[0, 24]]
            return tools_reply("inspect_evidence", {"request": _read(source["observation_id"])})
        feedback = pack["evidence_access_feedback"]
        assert feedback["status"] == "ALREADY_IN_CONTEXT"
        assert feedback["previously_delivered_ranges"] == [[0, 24]]
        assert feedback["missing_ranges"] == [] and feedback["delivery_code"] == "MODEL_RAW_BYTES_EXHAUSTED"
        assert feedback["ranges_in_this_request"] == []
        return tools_reply("abstain", {"reason": "Only a local observation was verified."})

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, operations={"READ_CLI"},
        quotas={BudgetResource.MODEL_RAW_BYTES: 24}, first_action_batch=True,
    )
    assert general == 4 and result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-8:]
    coverage = [row["new_confirmed_coverage_bytes"] for row in events(result, "diagnosis_progress")]
    assert coverage == [0, 24, 0]


@pytest.mark.parametrize("delivery_fits", [True, False])
async def test_replanning_uses_new_coverage_only_after_the_sdk_acknowledges_it(
    tmp_path, monkeypatch, delivery_fits,
):
    general = 0

    def provider(request):
        nonlocal general
        wire, payload, _, _ = _request(request)
        if "tools" not in wire:
            return completion(content=SCOPING)
        general += 1
        if general == 1:
            return tools_reply("read_cli", {"request": CLI})
        if general <= 4:
            return tools_reply("inspect_evidence", {"request": {"operation": "list_observations"}})
        pack = payload["context_pack"]
        if general == 5:
            assert payload["replanning"]
            [source] = pack["observation_summary"]
            return tools_reply("inspect_evidence", {"request": _read(source["observation_id"])})
        if general == 6:
            assert not payload["final_turn"] and not payload.get("replanning")
            assert payload["decision_input"]["investigation_progress"]["awaiting_evidence_confirmation"]
            if not delivery_fits:
                feedback = pack["evidence_access_feedback"]
                assert feedback["code"] == "ARCHIVE_SCAN_BYTES_EXHAUSTED"
                assert not feedback.get("windows")
                return tools_reply("inspect_evidence", {"request": {"operation": "list_observations"}})
            assert payload["evidence_working_set"]
            [source] = pack["evidence_summary"]
            return tools_reply("submit_reasoning_update", {"interpretations": [{
                "ref": "local:i", "statement": "This capture provides interface state.",
                "basis_refs": [source["evidence_id"]],
            }]})
        assert payload["decision_input"]["investigation_progress"]["consecutive_no_progress"] == (
            0 if delivery_fits else 4
        )
        assert payload["final_turn"] is not delivery_fits
        if not delivery_fits:
            assert payload["required_stop"] == "NO_PROGRESS"
        return tools_reply("abstain", {"reason": "The available property leaves the cause unknown."})

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, operations={"READ_CLI"},
        quotas=None if delivery_fits else {BudgetResource.ARCHIVE_SCAN_BYTES: len(CE_IF_OUT.encode())},
    )
    assert general == 7 and result.status is CaseStatus.ABSTAINED, events(result, "diagnosis_stopped")
    assert len(events(result, "diagnosis_replanning")) == 1
    if not delivery_fits:
        assert not events(result, "evidence_window_delivered")
        [stop] = events(result, "diagnosis_stopped")
        assert stop["terminal_action"] == "ABSTAIN" and stop["system_stop_code"] == "NO_PROGRESS"
        return
    coverage, cognition = events(result, "diagnosis_progress")[-2:]
    assert coverage["new_confirmed_coverage_bytes"] == 24
    assert cognition["changes"] == ["NEW_COMMITTED_KNOWLEDGE"]


@pytest.mark.parametrize("path", ["retry", "pool"])
async def test_terminal_sends_pending_coverage_without_replaying_history(tmp_path, monkeypatch, path):
    requests = []
    origin = None

    def provider(request):
        nonlocal origin
        wire, payload, receipts, _ = _request(request)
        if "tools" not in wire:
            return completion(content=SCOPING)
        requests.append(payload)
        if len(requests) == 1:
            return tools_reply("read_cli", {"request": CLI})
        if len(requests) == 2:
            [source] = payload["context_pack"]["observation_summary"]
            origin = source["observation_id"]
            return tools_reply("inspect_evidence", {"request": _read(origin)})
        if len(requests) == 3:
            assert "inspect_evidence" in payload["available_tools"]
            if path == "pool":
                return tools_reply(
                    "inspect_evidence", {"request": _read(origin)},
                    ("inspect_evidence", {"request": {**_read(origin), "byte_range": [24, 48]}}),
                )
            return httpx.Response(503, json={"error": {"message": "fixture retry"}})
        assert payload["required_stop"] == "LLM_LAST_CALL"
        assert payload["available_tools"] == [item["function"]["name"] for item in wire["tools"]]
        assert payload["available_tools"] == ["abstain"]
        assert wire["tool_choice"] == "required" and wire["parallel_tool_calls"] is False
        [window] = payload["evidence_working_set"]
        assert [window["start_byte"], window["end_byte"]] == ([24, 48] if path == "pool" else [0, 24])
        if path == "pool":
            replay, pending = (row["evidence_access_feedback"] for row in receipts)
            assert replay["status"] == "OMITTED" and not replay.get("windows")
            assert pending["ranges_in_this_request"] == [[24, 48]]
        return tools_reply("abstain", {"reason": "One local capture cannot establish the cause."})

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, operations={"READ_CLI"},
        quotas={BudgetResource.LLM_CALL: 5}, first_action_batch=True,
        base_url="https://api.openai.com/v1",
    )
    assert result.status is CaseStatus.ABSTAINED and len(requests) == 4
    dispatched = events(result, "evidence_working_set_dispatched")
    assert [row["charged_bytes"] for row in dispatched] == [24, 24]
    acknowledged = events(result, "evidence_window_delivered")
    if path == "retry":
        assert [row["invocation"] for row in acknowledged] == ["diagnosis:2:retry:1"]
    else:
        assert [row["start_byte"] for row in acknowledged] == [0, 24]
    [stop] = events(result, "diagnosis_stopped")
    assert stop["terminal_action"] == "ABSTAIN" and stop["system_stop_code"] == "LLM_LAST_CALL"
