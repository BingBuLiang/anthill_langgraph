"""Inspect the actual GDA recovery request and exercise its legal follow-up."""

import pytest
import test_runtime_p01 as runtime_fixture
from test_p3_s5_verification import claim, claim_rows, working_windows
from test_r1_multihop_integration import (
    CAPTURES,
    COMMAND,
    SEED,
    TRANSIT,
    _checked_wire,
    _environment,
    _observe,
)
from test_runtime_p01 import events, run_case, tools_reply

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI

TRANSIT_DEVICE = TRANSIT[0]
CANDIDATE = {
    "mechanism": "Route disposal at the transit may interrupt the affected channel.",
    "rationale": "Transit disposition could explain the observed failure.",
    "fault_targets": [TRANSIT_DEVICE],
}
STATEMENT = "The transit reports discarding traffic for this channel."
GAP = "The affected flow's return path was not observed."


@pytest.mark.parametrize("start", ["empty", "candidate", "report", "close"])
async def test_replanning_wire_guides_legal_investigation_or_close(tmp_path, monkeypatch, start):
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment(CAPTURES))
    turns = hva_turns = 0
    candidate_ref = report_ref = None
    saw_replanning = False
    guidance = []
    gda_windows = set()

    def provider(messages, payload):
        nonlocal turns, hva_turns, candidate_ref, report_ref, saw_replanning, guidance
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            hva_turns += 1
            if hva_turns == 1:
                return tools_reply(*_observe(TRANSIT_DEVICE))
            if hva_turns == 2:
                [actual] = [
                    row
                    for row in working_windows(payload, COMMAND)
                    if row["device"] == TRANSIT_DEVICE
                ]
                assert (
                    actual["text"] == CAPTURES[TRANSIT_DEVICE]
                    and actual["receipt_id"] not in gda_windows
                )
                return tools_reply(
                    "claim",
                    {
                        "claims": [
                            claim(
                                STATEMENT,
                                basis=[actual["evidence_ref"]],
                                verdict="SUPPORTED",
                                rationale="The transit table gives the reported disposition.",
                            )
                        ]
                    },
                )
            claim_ref = claim_rows(payload)[STATEMENT]["version_ref"]
            if hva_turns == 3:
                return tools_reply(
                    "relate",
                    {
                        "relations": [
                            {
                                "source_ref": claim_ref,
                                "target_ref": candidate_ref,
                                "relation": "SUPPORTS",
                                "reason": "The disposition is predicted by the candidate.",
                            }
                        ]
                    },
                )
            assert hva_turns == 4
            return tools_reply(
                "report",
                {
                    "status": "PROVISIONAL",
                    "basis_refs": [claim_ref],
                    "rationale": "Local disposal supports the candidate. Forwarding remains open.",
                    "unresolved": [GAP],
                },
            )

        turns += 1
        view = payload["context_pack"]
        progress = view["investigation_progress"]
        tools = payload["available_tools"]
        if turns == 1:
            return tools_reply(*_observe(SEED))
        windows = working_windows(payload, COMMAND)
        gda_windows.update(row["receipt_id"] for row in windows)
        [seed] = [row for row in windows if row["device"] == SEED]
        search = (
            "look",
            {
                "request": {
                    "operation": "search",
                    "observation_ids": [seed["observation_id"]],
                    "query": "absent-diagnostic-marker",
                }
            },
        )
        hypotheses = view.get("epistemic_state", {}).get("hypotheses", ())
        if hypotheses:
            candidate_ref = hypotheses[0]["version_ref"]
        feedback = payload.get("feedback") or {}
        if feedback.get("report_ref"):
            report_ref = feedback["report_ref"]
            assert feedback["status"] == "PROVISIONAL" and feedback["unresolved"] == [GAP]

        if payload.get("required_stop"):
            assert start == "close" and saw_replanning and payload["required_stop"] == "NO_PROGRESS"
            assert not {"hypothesize", "verify", "revise", "observe"}.intersection(tools)
            assert "conditional_paths" not in progress
            return tools_reply(
                "respond", {"decision": "abstain", "summary": "A mechanism remains unknown."}
            )

        if payload.get("replanning"):
            assert not saw_replanning and progress["consecutive_no_progress"] == 3
            saw_replanning = True
            guidance = progress["conditional_paths"]
            assert payload["execution_phase"] == "INVESTIGATION"
            if start in {"empty", "close"}:
                assert "hypothesize" in tools and "verify" not in tools
                assert not view.get("retained_spans") and not hypotheses
                assert any("use hypothesize" in path for path in guidance)
                assert all("Use verify" not in path for path in guidance)
                if start == "empty":
                    return tools_reply("hypothesize", {"hypotheses": [CANDIDATE]})
                return tools_reply(*search)
            if start == "candidate":
                assert "verify" in tools and any("Use verify" in path for path in guidance)
            else:
                assert report_ref and "revise" in tools
                assert any("applicable independent REPORT" in path for path in guidance)

        if turns == 2 and start in {"candidate", "report"}:
            return tools_reply("hypothesize", {"hypotheses": [CANDIDATE]})
        should_verify = (
            (start == "empty" and saw_replanning and hypotheses and hva_turns == 0)
            or (start == "candidate" and payload.get("replanning"))
            or (start == "report" and turns == 3)
        )
        if should_verify:
            assert "verify" in tools and not payload.get("required_stop")
            if start == "empty":
                assert progress["consecutive_no_progress"] == 0
                assert "NEW_COMMITTED_KNOWLEDGE" in progress["last_round"]["changes"]
            return tools_reply(
                "verify",
                {
                    "target_hypotheses": [candidate_ref],
                    "coverage": "full_mechanism",
                    "question": "Can the transit disposition explain this failure?",
                    "rationale": "Determine whether the local condition explains the incident.",
                    "focus_devices": [TRANSIT_DEVICE],
                },
            )
        if saw_replanning and report_ref:
            if hypotheses[0].get("evidence_assessment") != "PROVISIONAL":
                return tools_reply(
                    "revise",
                    {
                        "ref": candidate_ref,
                        "status": "PROVISIONAL",
                        "report_refs": [report_ref],
                        "rationale": "The independent report supports the local disposition.",
                    },
                )
            return tools_reply(
                "respond",
                {
                    "decision": "partial",
                    "summary": "Independent evidence corroborated local disposal.",
                    "hypotheses": [candidate_ref],
                    "reports": [report_ref],
                    "unresolved": [GAP],
                },
            )
        return tools_reply(*search)

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path,
        monkeypatch,
        dispatch,
        operations={READ_CLI},
        devices=(SEED, *TRANSIT),
        question=f"{SEED} cannot reach channel A.",
        excluded_fault_targets=(SEED,),
        scoping_limits=ScopingLimits(max_calls=0, case_reserve=()),
        first_action_batch=True,
        quotas={BudgetResource.LLM_CALL: 36, BudgetResource.NETWORK_READ: 10},
    )
    if errors:
        raise errors[0]
    [replanning] = events(result, "diagnosis_replanning")
    assert replanning["conditional_paths"] == guidance
    assert result.diagnostic_decision == ("abstain" if start == "close" else "partial")
    assert len(events(result, "verification_started")) == (0 if start == "close" else 1)
    if start != "close":
        [report] = result.context_pack.prior_verification_reports
        assert hva_turns == 4 and report["delivered"] and report["adopted_in_revise"]
    with store.transaction(write=False) as tx:
        assert tx.get(result.case_id).diagnosis_result == result.diagnosis_result


async def test_repeated_candidate_and_rationale_only_edits_do_not_reset_stall(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment(CAPTURES))
    turns = 0

    def provider(_, payload):
        nonlocal turns
        turns += 1
        if turns == 1:
            return tools_reply("hypothesize", {"hypotheses": [CANDIDATE]})
        state = payload["context_pack"]["epistemic_state"]["hypotheses"]
        if turns == 2:
            duplicate = {
                **CANDIDATE,
                "mechanism": "  ".join(CANDIDATE["mechanism"].split()),
                "rationale": "A restatement of the same mechanism.",
            }
            return tools_reply("hypothesize", {"hypotheses": [duplicate]})
        if turns == 3:
            invalid = {**CANDIDATE, "fault_targets": ["unknown-device"]}
            return tools_reply("hypothesize", {"hypotheses": [invalid]})
        if turns <= 5:
            return tools_reply(
                "revise", {"ref": state[0]["version_ref"], "rationale": f"Restatement {turns}."}
            )
        assert payload["required_stop"] == "NO_PROGRESS"
        return tools_reply(
            "respond", {"decision": "abstain", "summary": "No further observations."}
        )

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, _ = await run_case(
        tmp_path,
        monkeypatch,
        dispatch,
        operations={READ_CLI},
        devices=(SEED, TRANSIT_DEVICE),
        quotas={BudgetResource.NETWORK_READ: 0},
        scoping_limits=ScopingLimits(max_calls=0, case_reserve=()),
        first_action_batch=True,
    )
    if errors:
        raise errors[0]
    progress = [
        row
        for row in events(result, "diagnosis_progress")
        if row["outcome"] == "COGNITION_COMMITTED"
    ]
    assert [row["consecutive_no_progress"] for row in progress] == [0, 1, 2, 3]
    assert [row["changes"] for row in progress] == [["NEW_COMMITTED_KNOWLEDGE"], [], [], []]
    assert events(result, "diagnosis_turn_rejected")
    assert not events(result, "diagnosis_replanning")
