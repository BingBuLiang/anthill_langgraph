"""P1B through the production SDK, Case admission, and SQLite journal."""

import json

import pytest
from test_runtime_p01 import (
    PREFIX,
    READ_ROUTE,
    SCOPING,
    completion,
    events,
    inspect_stdout,
    run_case,
    tools_reply,
)

from anthill.case.orchestration.turn_admission import TurnAdmissionService
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.enums import CaseStatus

HYPOTHESIS = {
    "ref": "local:h",
    "mechanism": "Possible import filtering",
    "rationale": "A bounded candidate",
}
LIST = {"request": {"operation": "list_observations"}}


def request_turn(request):
    request = json.loads(request.content)
    if "tools" not in request:
        return None, {}
    messages = request["messages"]
    return json.loads(messages[-1]["content"]), {
        row["tool_call_id"]: json.loads(row["content"]) for row in messages if row["role"] == "tool"
    }


@pytest.mark.parametrize(
    "mode",
    [
        "pool",
        "invalid_source",
        "local_query",
        "partial_pool",
        "write_failure",
        "replay",
        "duplicate",
        "terminal",
        "terminal_rejected",
        "mixed_terminal",
    ],
)
async def test_reasoning_commit_and_companions(tmp_path, monkeypatch, mode):
    rounds = 0
    refs = {}
    ref = None
    if mode == "write_failure":
        append = DomainTransaction.append_diagnosis_event

        def fail_write(self, case, sequence, entry):
            if entry["kind"] == "diagnosis_turn" and "local_refs" in entry["payload"]:
                raise RuntimeError("injected journal write failure")
            return append(self, case, sequence, entry)

        monkeypatch.setattr(DomainTransaction, "append_diagnosis_event", fail_write)
    if mode == "replay":
        review = TurnAdmissionService.review_reasoning

        def replay(self, delta, revision, stop, key, *, defer_progress):
            result = review(self, delta, revision, stop, key, defer_progress=defer_progress)
            if result[1] is None:
                revision_after_commit = self.session.case.revision
                assert (
                    review(self, delta, revision, stop, key, defer_progress=defer_progress)
                    == result
                )
                assert self.session.case.revision == revision_after_commit
            return result

        monkeypatch.setattr(TurnAdmissionService, "review_reasoning", replay)

    def provider(request):
        nonlocal rounds, ref
        payload, receipts = request_turn(request)
        if payload is None:
            return completion(content=SCOPING)
        rounds += 1
        if rounds == 1:
            return tools_reply("read_network", READ_ROUTE)
        if rounds == 2:
            [evidence] = payload["context_pack"]["evidence_summary"]
            ref = evidence["evidence_id"]
            return tools_reply(
                "inspect_evidence",
                {"request": inspect_stdout(evidence["observation_id"], PREFIX)["request"]},
            )
        if rounds == 3:
            delta = {
                "interpretations": [
                    {
                        "ref": "local:c",
                        "statement": "The local record provides a routing observation",
                        "basis_refs": ["ev:missing" if mode == "invalid_source" else ref],
                        "hypothesis_refs": ["local:h"],
                    }
                ],
                "hypotheses": [
                    {
                        **HYPOTHESIS,
                        "basis_refs": ["local:c"],
                        "necessary_question_refs": ["local:q"],
                    }
                ],
                "questions": [
                    {
                        "ref": "local:q",
                        "question": "Which stage changed the route?",
                        "hypothesis_refs": ["local:h"],
                    }
                ],
            }
            if mode == "duplicate":
                delta["hypotheses"].append(HYPOTHESIS)
            if mode == "terminal":
                return tools_reply(
                    "abstain",
                    {"reason": "Unknown path", "blocking_unknown_refs": ["local:q"]},
                    ("submit_reasoning_update", delta),
                )
            if mode == "terminal_rejected":
                return tools_reply(
                    "abstain",
                    {"reason": "Unknown path", "blocking_unknown_refs": ["local:h"]},
                    ("submit_reasoning_update", delta),
                )
            if mode == "mixed_terminal":
                return tools_reply(
                    "abstain",
                    {"reason": "Unknown path"},
                    ("submit_reasoning_update", delta),
                    ("inspect_evidence", LIST),
                )
            query_ref = (
                "local:c"
                if mode == "local_query"
                else ("span:unknown" if mode == "partial_pool" else ref)
            )
            return tools_reply(
                "inspect_evidence",
                {"request": {"operation": "inspect", "ref": query_ref}},
                ("submit_reasoning_update", delta),
                ("inspect_evidence", LIST),
            )
        assert rounds == 4
        state = payload["context_pack"].get("epistemic_state", {})
        if mode in {"invalid_source", "duplicate", "local_query", "mixed_terminal"}:
            assert not state.get("hypotheses") and not state.get("interpretations")
            expected = "OK" if mode == "invalid_source" else "REJECTED"
            if mode == "invalid_source":
                assert receipts["call-1"]["status"] == "REJECTED"
                assert receipts["call-2"]["status"] == "OK"
            assert receipts["call-0"]["status"] == expected
        else:
            refs.update(receipts["call-1"]["local_refs"])
            [hypothesis], [interpretation], [question] = (
                state["hypotheses"],
                state["interpretations"],
                state["critical_unknowns"],
            )
            assert hypothesis["ref"] == refs["local:h"]
            assert hypothesis["basis_refs"] == [refs["local:c"]]
            assert "supports" not in hypothesis and "evidence_assessment" not in hypothesis
            assert question["ref"] == refs["local:q"]
            assert hypothesis["necessary_unknown_refs"] == [question["ref"]]
            assert (
                interpretation["basis_refs"] == [ref] and interpretation["ref"] == refs["local:c"]
            )
            if mode == "terminal_rejected":
                assert receipts["call-0"]["code"] == "DECISION_REF_WRONG_TYPE"
                assert receipts["call-1"]["committed"]
            else:
                assert receipts["call-0"]["status"] == (
                    "REJECTED" if mode == "partial_pool" else "OK"
                )
                assert receipts["call-2"]["status"] == "OK"
        return tools_reply("abstain", {"reason": "Fixture complete"})

    result, store = await run_case(tmp_path, monkeypatch, provider, first_action_batch=True)
    assert result.status is (
        CaseStatus.FAILED if mode == "write_failure" else CaseStatus.ABSTAINED
    ), (result.rendered_answer, result.diagnosis_trace[-12:])
    if mode == "terminal":
        assert rounds == 3
    with store.transaction(write=False) as tx:
        recorded = tx.diagnosis_events(result.case_id)
    commits = [
        row["payload"]
        for row in recorded
        if row["kind"] == "diagnosis_turn" and "local_refs" in row["payload"]
    ]
    if mode in {"pool", "partial_pool", "terminal", "terminal_rejected", "replay"}:
        [commit] = commits
        assert commit["invocation"] == "diagnosis:2" and commit["tool_call_id"] == "call-1"
        assert commit["local_refs"]["local:h"].startswith("hyp:")
    else:
        assert not commits
        assert len(events(result, "evidence_access")) == (3 if mode == "invalid_source" else 1)


@pytest.mark.parametrize(
    "defect", ["missing", "type", "source_cycle", "replacement_cycle", "question_cycle"]
)
async def test_invalid_local_graph_is_atomic(tmp_path, monkeypatch, defect):
    rounds = 0

    def provider(request):
        nonlocal rounds
        payload, receipts = request_turn(request)
        if payload is None:
            return completion(content=SCOPING)
        rounds += 1
        if rounds == 1:
            delta = {"hypotheses": [HYPOTHESIS]}
            if defect in {"missing", "type"}:
                delta["questions"] = [
                    {
                        "ref": "local:q",
                        "question": "Why?",
                        "hypothesis_refs": [
                            "local:missing" if defect == "missing" else "local:q",
                        ],
                    }
                ]
            elif defect == "question_cycle":
                delta["questions"] = [
                    {
                        "ref": f"local:{ref}",
                        "question": "Why?",
                        "hypothesis_refs": ["local:h"],
                        "supersedes_ref": f"local:{other}",
                    }
                    for ref, other in (("a", "b"), ("b", "a"))
                ]
            else:
                delta["interpretations"] = [
                    {
                        "ref": f"local:{ref}",
                        "statement": "Derived reading",
                        "basis_refs": [f"local:{other}"],
                        **(
                            {"supersedes_ref": f"local:{other}"}
                            if defect == "replacement_cycle"
                            else {}
                        ),
                    }
                    for ref, other in (("a", "b"), ("b", "a"))
                ]
            return tools_reply("submit_reasoning_update", delta)
        assert not payload["committed_hypothesis_refs"]
        issue = receipts["call-0"]["issue"]
        assert (
            issue["code"]
            == {
                "missing": "REASONING_REF_NOT_FOUND",
                "type": "REASONING_REF_WRONG_TYPE",
                "source_cycle": "CYCLIC_INTERPRETATION_DEPENDENCY",
                "replacement_cycle": "CYCLIC_INTERPRETATION_SUPERSEDES",
                "question_cycle": "CYCLIC_QUESTION_SUPERSEDES",
            }[defect]
        )
        return tools_reply("abstain", {"reason": "Fixture complete"})

    result, _ = await run_case(tmp_path, monkeypatch, provider, first_action_batch=True)
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert rounds == 2


async def test_reasoning_lifecycle_replay_and_current_projection(tmp_path, monkeypatch):
    ref = None
    rounds = 0
    ids = {}
    revised = None

    def provider(request):
        nonlocal rounds, ref, revised
        payload, receipts = request_turn(request)
        if payload is None:
            return completion(content=SCOPING)
        rounds += 1
        state = payload["context_pack"].get("epistemic_state", {})
        if rounds == 1:
            return tools_reply("read_network", READ_ROUTE)
        if rounds == 2:
            [evidence] = payload["context_pack"]["evidence_summary"]
            ref = evidence["evidence_id"]
            return tools_reply(
                "inspect_evidence",
                {
                    "request": inspect_stdout(evidence["observation_id"], PREFIX)["request"],
                },
            )
        if rounds == 3:
            return tools_reply(
                "submit_reasoning_update",
                {
                    "interpretations": [
                        {
                            "ref": "local:c2",
                            "statement": "Derived reading",
                            "basis_refs": ["local:c1"],
                        },
                        {"ref": "local:c1", "statement": "Raw reading", "basis_refs": [ref]},
                    ],
                    "hypotheses": [
                        {
                            **HYPOTHESIS,
                            "basis_refs": ["local:c2"],
                            "necessary_question_refs": ["local:q"],
                        }
                    ],
                    "questions": [
                        {
                            "ref": "local:q",
                            "question": "Does this condition hold?",
                            "hypothesis_refs": ["local:h"],
                        },
                        {
                            "ref": "local:side",
                            "question": "Does the side branch matter?",
                            "hypothesis_refs": ["local:h"],
                        },
                    ],
                },
            )
        if rounds == 4:
            ids.update(receipts["call-0"]["local_refs"])
            revised = {
                "hypotheses": [
                    {
                        "ref": ids["local:h"],
                        "rationale": "Revised plain-language rationale",
                        "investigation_priority": "STOPPED",
                    }
                ]
            }
            return tools_reply(
                "submit_reasoning_update",
                {
                    **revised,
                    "interpretations": [
                        {
                            "ref": "local:new",
                            "statement": "Replacement reading",
                            "basis_refs": [ref],
                            "supersedes_ref": ids["local:c1"],
                        }
                    ],
                    "question_updates": [
                        {
                            "question_ref": ids["local:q"],
                            "outcome": "DROPPED",
                            "reason": "Still unresolved",
                        },
                        {
                            "question_ref": ids["local:side"],
                            "outcome": "DROPPED",
                            "reason": "Optional branch",
                        },
                    ],
                },
            )
        if rounds == 5:
            [row] = state["hypotheses"]
            assert row["mechanism"] == HYPOTHESIS["mechanism"]
            assert row["investigation_priority"] == "STOPPED"
            assert not row.get("basis_refs")
            assert [item["statement"] for item in state["interpretations"]] == [
                "Replacement reading"
            ]
            assert {item["ref"] for item in state["critical_unknowns"]} == {ids["local:q"]}
            assert row["necessary_unknown_refs"] == [ids["local:q"]]
            assert not payload.get("admission_feedback")
            return tools_reply("submit_reasoning_update", revised)
        if rounds == 6:
            return tools_reply("abstain", {"reason": "Necessary condition remains unresolved"})
        raise AssertionError(rounds)

    result, store = await run_case(tmp_path, monkeypatch, provider, first_action_batch=True)
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert rounds == 6
    [hypothesis] = result.context_pack.epistemic_state.hypotheses
    assert hypothesis.revisions == (2, 3)
    questions = result.context_pack.epistemic_state.critical_unknowns
    assert {row.disposition for row in questions} == {"DROPPED"}
    from anthill.case.orchestration.epistemic_state import EpistemicState

    replay = EpistemicState(case_id=result.case_id)
    with store.transaction(write=False) as tx:
        for row in tx.diagnosis_events(result.case_id):
            if row["kind"] == "diagnosis_turn":
                replay.record_turn(row["payload"], revision=row["payload"]["diagnosis_revision"])
    assert len(replay.interpretation_history) == 3
    assert replay.summary().hypotheses[0].revisions == (2, 3)
    assert not replay.interpretation_is_current(ids["local:c2"], 2)
    progress = [
        row
        for row in events(result, "diagnosis_progress")
        if row["outcome"] == "SUBMIT_REASONING_UPDATE"
    ]
    assert len(progress) == 3 and progress[-1]["changes"] == []


async def test_cognition_rejects_external_case_revision_then_uses_fresh_snapshot(
    tmp_path, monkeypatch
):
    from anthill.case.sqlite_store import SQLiteDomainStore

    rounds = 0

    def provider(request):
        nonlocal rounds
        payload, receipts = request_turn(request)
        if payload is None:
            return completion(content=SCOPING)
        rounds += 1
        if rounds == 1:
            with SQLiteDomainStore(tmp_path / "p01.db").transaction() as tx:
                before = tx.get("case:p01")
                tx.replace(before.advance(CaseStatus.RUNNING), before.revision)
        if rounds <= 2:
            if rounds == 2:
                assert receipts["call-0"]["code"] == "MODEL_CASE_CONTEXT_CHANGED"
                assert not payload["committed_hypothesis_refs"]
            return tools_reply("submit_reasoning_update", {"hypotheses": [HYPOTHESIS]})
        assert rounds == 3 and receipts["call-0"]["committed"]
        return tools_reply("abstain", {"reason": "No evidence for an independent conclusion."})

    result, _ = await run_case(tmp_path, monkeypatch, provider, first_action_batch=True)
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    [hypothesis] = result.context_pack.epistemic_state.hypotheses
    assert hypothesis.revisions == (1,)


async def test_raw_budget_zero_allows_reasoning_and_metadata(tmp_path, monkeypatch):
    from anthill.contracts.enums import BudgetResource

    rounds = 0

    def provider(request):
        nonlocal rounds
        payload, receipts = request_turn(request)
        if payload is None:
            return completion(content=SCOPING)
        rounds += 1
        if rounds == 1:
            assert not payload["required_stop"]
            return tools_reply(
                "submit_reasoning_update", {"hypotheses": [HYPOTHESIS]},
                ("inspect_evidence", LIST),
            )
        assert rounds == 2 and receipts["call-0"]["committed"]
        assert receipts["call-1"]["status"] == "OK"
        return tools_reply("abstain", {"reason": "Fixture complete"})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, first_action_batch=True,
        quotas={BudgetResource.MODEL_RAW_BYTES: 0},
    )
    assert result.status is CaseStatus.ABSTAINED
    assert not events(result, "evidence_working_set_dispatched")
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert budget.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == 0
