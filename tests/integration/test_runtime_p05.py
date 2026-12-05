"""P05 receipt, admission and closing through the production Host and SDK."""

import json

import pytest
from fixtures.route_evidence import RECEIVED_RAW
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from gda_fixtures import verifier_evidence_feedback

from anthill.case.diagnosis_trace import recover_diagnosis_trace
from anthill.contracts.enums import BudgetResource, CaseStatus

pytestmark = pytest.mark.usefixtures("named_reasoning_refs")

PEER_TARGET = {
    "device": "CE", "vrf": "default", "afi_safi": "ipv4", "table": "adj_rib_out",
    "peer": "192.0.2.6", "prefix": "10.10.10.0/24",
}
SELECTED = "10.10.10.0/24"
EXCLUDED = "10.20.20.0/24"
STDERR = "% Can't open configuration file /etc/frr/vtysh.conf due to 'No such file or directory'.\n"
LONG_IMPACT = (
    "This observation establishes advertised membership in the current view. "
    "The receiving router's decision is still unresolved. "
) * 8


def _goal(target=PEER_TARGET):
    return tools_reply(
        "verify_open",
        {
            "goal": {
                "mode": "premise",
                "question": "Is the route advertised to the selected peer?",
                "related_hypotheses": ["H"],
            },
            "targets": [target],
        },
    )


def _hypothesis():
    return tools_reply("submit_reasoning_update", {"hypotheses": [{
        "ref": "local:H", "mechanism": "Export filtering prevents route receipt",
        "rationale": "Check the advertised view.",
    }]})


def _read_peer(target=PEER_TARGET):
    return tools_reply("read_network", {
        "device": target["device"], "operation": "READ_BGP_ROUTE",
        "scope": {key: target[key] for key in ("vrf", "afi_safi", "table")},
        "args": {key: target[key] for key in ("peer", "prefix")},
        "purpose": "Inspect the exact advertised prefix.",
    })


@pytest.mark.parametrize("closing", ["long", "old_tool", "bad_ref", "local_report", "oversized"])
async def test_exact_peer_projection_and_report(tmp_path, monkeypatch, closing):
    general = hva = 0
    seen = {}
    raw = json.loads(RECEIVED_RAW.replace(b"receivedRoutes", b"advertisedRoutes"))
    path = raw["advertisedRoutes"][SELECTED]
    raw["advertisedRoutes"][SELECTED] = [path, {**path, "path": "65000 65001"}]
    body = json.dumps(raw).encode()

    def provider(request):
        nonlocal general, hva
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            hva += 1
            if hva == 1:
                return _read_peer()
            if hva == 2:
                [source] = payload["context"]["evidence_summary"]
                return tools_reply("inspect_evidence", {"request": {
                    "operation": "inspect", "ref": source["evidence_id"],
                }})
            if hva == 3:
                feedback = verifier_evidence_feedback(payload, messages)
                assert feedback["status"] == "OK", feedback
                view = feedback["normalized_evidence"]
                assert "windows" not in feedback and view.get("source_span") is None
                assert EXCLUDED not in json.dumps(feedback)
                assert view["fact"]["selection"]["prefix"] == SELECTED
                assert view["fact"]["presence"] == "OBSERVED"
                assert len(view["fact"]["paths"]) == 2
                assert view["coverage"]["negative_proof"] == "OPEN_WORLD"
                seen["evidence"] = view
                ref = view["evidence_id"]
                conditions = [{"ref": "local:gap", "role": "DISCRIMINATING",
                               "statement": "Downstream acceptance is unknown."}]
                subject = "current_goal"
                if closing == "local_report":
                    subject = "local:peer"
                    conditions.append({"ref": subject, "role": "NECESSARY",
                                       "statement": "The prefix is advertised to this peer."})
                proposal = {"conditions": conditions, "assessments": [{
                    "ref": "local:a", "subject": subject, "judgment": "PROVISIONAL",
                    "rationale": "The target is advertised on this peer view.", "basis_refs": [ref],
                }]}
                if closing == "local_report":
                    return tools_reply("submit_verification_update", proposal,
                                       ("report", {"assessment_refs": ["local:a"]}))
                return tools_reply("submit_verification_update", proposal)
            assert payload["available_tools"] == ["report", "submit_verification_update"]
            assert payload["closing_reason"] == "BUDGET_EXCEEDED"
            assert "parallel_tool_calls" not in wire
            assert wire["tool_choice"] == "required"
            [existing] = payload["progress"]["admitted_assessments"]
            if closing == "old_tool":
                return _read_peer()
            if closing == "oversized":
                return tools_reply("report", {"summary": "x" * 70_000})
            if closing == "bad_ref":
                return tools_reply("report", {"assessment_refs": ["assess:unknown"]})
            return tools_reply("report", {"summary": LONG_IMPACT,
                                          "assessment_refs": [existing["assessment_id"]]})
        general += 1
        if general == 1:
            return _hypothesis()
        if general == 2:
            return _goal()
        if general == 3:
            assert EXCLUDED not in json.dumps(payload["feedback"])
            assert seen["evidence"]["evidence_id"] not in {
                row["evidence_id"] for row in payload["context_pack"]["evidence_summary"]
            }
            [assessment] = payload["feedback"]["accepted_assessments"]
            seen["assessment_id"] = assessment["assessment_id"]
            assert assessment["proposal"]["assessment"] == "PROVISIONAL"
            return tools_reply("submit_reasoning_update", {"hypotheses": [{
                "ref": "H", "evidence_assessment": "PROVISIONAL",
                "conflicts": [{"meaning": "The assigned peer view had the target route.",
                               "basis_ids": [seen["assessment_id"]]}],
            }]})
        assert payload.get("admission_feedback") is None
        return tools_reply("abstain", {"reason": "Downstream acceptance remains unknown."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, quotas={BudgetResource.LLM_CALL: 9},
        peer_view=body, peer_stderr=STDERR, base_url="https://api.openai.com/v1",
    )
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-10:]
    assert (general, hva) == (4, 3 if closing == "local_report" else 4)
    [report] = events(result, "verification_report")
    [accepted] = report["accepted_assessments"]
    assert accepted["assessment_id"] == seen["assessment_id"]
    [hypothesis] = result.context_pack.epistemic_state.hypotheses
    assert hypothesis.conflicts[0].basis_ids == (seen["assessment_id"],)
    [delivery] = events(result, "evidence_projection_delivered")
    assert delivery["evidence_id"] == seen["evidence"]["evidence_id"]
    assert not events(result, "evidence_window_delivered")
    [report_delivery] = events(result, "verification_report_delivered")
    assert report_delivery["assessment_refs"] == [seen["assessment_id"]]
    assert any("NEW_COMMITTED_KNOWLEDGE" in row["changes"]
               for row in events(result, "diagnosis_progress"))
    if closing == "long":
        assert report["decision_impact"] == LONG_IMPACT
    if closing in {"old_tool", "oversized"}:
        assert report["stop_reason"] == "BUDGET_EXCEEDED"
        assert report["interaction_error"] == (
            "TOOL_NOT_EXPOSED" if closing == "old_tool" else "TOOL_ARGUMENTS_TOO_LARGE"
        )
    if closing == "bad_ref":
        assert report["report_issues"]
    with store.transaction(write=False) as tx:
        [source] = tx.observations(result.case_id)
        projection = next(row for row in tx.evidence(result.case_id)
                          if row.evidence_id == seen["evidence"]["evidence_id"])
        assert projection.observation_id == source.observation_id
        assert projection.fact["archive_digest"] == delivery["archive_digest"]
    assert len(events(result, "verification_read_admitted")) == 1
    recovered = recover_diagnosis_trace(store, result.case_id)
    [work] = recovered["verification_tasks"]
    assert work["report"]["accepted_assessments"][0]["assessment_id"] == seen["assessment_id"]
    assert not recovered["budgets"]["VERIFICATION"]["pending_leases"]


async def test_repeated_reference_error_reaches_wire_and_closes(tmp_path, monkeypatch):
    general = hva = 0

    def provider(request):
        nonlocal general, hva
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            hva += 1
            if hva == 1:
                return _read_peer()
            if hva == 2:
                [source] = payload["context"]["evidence_summary"]
                return tools_reply("inspect_evidence", {"request": {
                    "operation": "inspect", "ref": source["evidence_id"],
                    "stream": "stdout", "byte_range": [0, 16],
                }})
            feedback = verifier_evidence_feedback(payload, messages)
            [reply] = [row for row in messages if row["role"] == "tool"]
            assert reply["tool_call_id"] == "call-0"
            code = "RAW_CAPTURE_OUTSIDE_ASSIGNMENT" if hva == 3 else "EVIDENCE_NOT_FOUND"
            assert code in json.loads(reply["content"])["codes"]
            assert feedback["code"] == code
            if hva > 3:
                assert feedback["field_path"] == "evidence_id"
                if hva == 4:
                    assert "list_observations" in feedback["next_step"]
                else:
                    assert "next_step" not in feedback
            if hva == 5:
                assert payload["available_tools"] == ["report"]
                return tools_reply("report", {"reason": "The archive could not be inspected using those inputs."})
            return tools_reply("inspect_evidence", {"request": {
                "operation": "inspect", "ref": "ev:missing",
            }})
        general += 1
        if general == 1:
            return _hypothesis()
        if general == 2:
            return _goal()
        return tools_reply("abstain", {"reason": "No admissible verification was delivered."})

    result, _ = await run_case(tmp_path, monkeypatch, provider,
                               peer_view=RECEIVED_RAW.replace(b"receivedRoutes", b"advertisedRoutes"))
    assert (general, hva) == (3, 5), result.diagnosis_trace[-10:]
    rejected = [row for row in events(result, "evidence_access") if row["status"] == "REJECTED"]
    assert [row["code"] for row in rejected] == [
        "RAW_CAPTURE_OUTSIDE_ASSIGNMENT", "EVIDENCE_NOT_FOUND", "EVIDENCE_NOT_FOUND",
    ]
    assert rejected[1]["parameters_sha256"] == rejected[2]["parameters_sha256"]
    assert rejected[2]["usage"] == {}
    inspected = [row for row in events(result, "verification_action_result")
                 if row["action_kind"] == "INSPECT_EVIDENCE"]
    assert [row["rejections_after"] for row in inspected] == [1, 2, 3]


async def test_gda_retry_exhaustion_uses_one_terminal_opportunity(tmp_path, monkeypatch):
    general = 0

    def provider(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        general += 1
        messages = wire["messages"]
        if general <= 2:
            return tools_reply("abstain", {"reason": "first"}, ("abstain", {"reason": "second"}))
        payload = json.loads(messages[-1]["content"])
        assert payload["required_stop"] == "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED"
        assert payload["available_tools"] == ["abstain"] and payload["remaining_llm_calls"] > 1
        paired = {row["tool_call_id"]: json.loads(row["content"]) for row in messages
                  if row["role"] == "tool"}
        assert set(paired) == {"call-0", "call-1"}
        assert all(row["code"] == "SINGLE_ACTION_REQUIRED" and not row["executed"]
                   for row in paired.values())
        return tools_reply("abstain", {"reason": "The permitted terminal action is sufficient."})

    result, _ = await run_case(tmp_path, monkeypatch, provider)
    assert general == 3
    [stop] = events(result, "diagnosis_stopped")
    assert stop["terminal_action"] == "ABSTAIN"
    assert stop["stop_code"] == "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED"


async def test_hypothesis_rephrasing_does_not_reset_case_stall_count(tmp_path, monkeypatch):
    general = 0

    def provider(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        general += 1
        if general == 1:
            return _hypothesis()
        if general <= 4:
            return tools_reply("submit_reasoning_update", {"hypotheses": [{
                "ref": "H", "rationale": f"Revision {general} of an unverified explanation.",
            }]})
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        assert payload["required_stop"] == "NO_PROGRESS"
        assert payload["available_tools"] == ["abstain"]
        return tools_reply("abstain", {"reason": "Rephrasing supplied no further evidence."})

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, quotas={BudgetResource.NETWORK_READ: 0},
    )
    assert general == 5 and result.status is CaseStatus.ABSTAINED
    assert not events(result, "diagnosis_replanning")
    steps = [row for row in events(result, "diagnosis_progress")
             if row["outcome"] == "SUBMIT_REASONING_UPDATE"]
    assert [step["consecutive_no_progress"] for step in steps] == [0, 1, 2, 3]
    assert steps[0]["changes"] == ["NEW_COMMITTED_KNOWLEDGE"]
    assert all(step["changes"] == [] for step in steps[1:])


@pytest.mark.parametrize("child_calls", [0, 2])
async def test_child_budget_preserves_parent_terminal_call(tmp_path, monkeypatch, child_calls):
    general = hva = 0

    def provider(request):
        nonlocal general, hva
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            hva += 1
            if hva == 1:
                assert "read_network" in payload["available_tools"]
                assert payload["progress"]["remaining_budget"]["LLM_CALL"] == 2
                return _read_peer()
            assert payload["available_tools"] == ["report"]
            return tools_reply("report", {"reason": "No call remains to inspect the observation."})
        general += 1
        if general == 1:
            return _hypothesis()
        if general == 2 and child_calls:
            return _goal()
        if child_calls:
            assert payload["feedback"]["stop_reason"] == "BUDGET_EXCEEDED"
            assert payload["available_tools"] == ["abstain"]
        else:
            assert "verify_open" not in payload["available_tools"]
        return tools_reply("abstain", {"reason": "Current material leaves the mechanism open."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider,
        peer_view=RECEIVED_RAW.replace(b"receivedRoutes", b"advertisedRoutes"),
        quotas={BudgetResource.LLM_CALL: 6 if child_calls else 4},
    )
    assert result.status is CaseStatus.ABSTAINED
    assert (general, hva) == (3 if child_calls else 2, child_calls)
    spent = recover_diagnosis_trace(store, result.case_id)["budgets"]["VERIFICATION"]
    assert spent["used"]["LLM_CALL"] == (6 if child_calls else 3)
    assert not spent["pending_leases"]
    assert not events(result, "verification_assessment_committed")


async def test_sdk_hva_input_rejection_is_not_charged(tmp_path, monkeypatch):
    from anthill.infrastructure.agent_backends import structured_openai

    original = structured_openai.OpenAIStructuredModel._propose_once

    async def bounded(self, role, *args, **kwargs):
        if role != "diagnosis.verifier":
            return await original(self, role, *args, **kwargs)
        with monkeypatch.context() as guard:
            guard.setattr(structured_openai, "MAX_INPUT_BYTES", 1)
            return await original(self, role, *args, **kwargs)

    monkeypatch.setattr(structured_openai.OpenAIStructuredModel, "_propose_once", bounded)
    general = 0

    def provider(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        assert not messages[0]["content"].startswith("# Hypothesis Verification Agent")
        general += 1
        if general == 1:
            return _hypothesis()
        if general == 2:
            return _goal()
        payload = json.loads(messages[-1]["content"])
        assert payload["feedback"]["stop_reason"] == "LLM_INPUT_LIMIT"
        return tools_reply("abstain", {"reason": "The verification request could not be sent."})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert (result.status, general) == (CaseStatus.ABSTAINED, 3)
    [failure] = events(result, "verification_model_failure")
    assert failure["code"] == "LLM_INPUT_LIMIT" and not failure["dispatched"]
    assert not failure["precharged"]
    [work] = recover_diagnosis_trace(store, result.case_id)["verification_tasks"]
    assert not work["resource_usage"]
    assert events(result, "diagnosis_stopped")[0]["verification_budget_used"]["LLM_CALL"] == 4
