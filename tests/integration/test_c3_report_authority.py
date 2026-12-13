"""Production authority edge cases supplement the five-field matrix in test_runtime_evaluation."""

from collections import Counter

import pytest
from test_runtime_evaluation import (
    CASE,
    FACT,
    GDA,
    HVA,
    INSPECT,
    WAIT,
    append_observation,
    diagnose,
    proposal,
)

from anthill.case.records import CaseStatus
from anthill.host.resources import BudgetResource
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore


@pytest.mark.parametrize(
    "scenario",
    [
        "commit_failed",
        "forged_citation",
        "status_without_evaluation",
        "wrong_target",
        "claim_without_evidence",
        "unsupported_basis",
        "metadata_spoof",
        "unversioned_target",
    ],
)
async def test_native_report_controls_complete_rca(tmp_path, monkeypatch, scenario):
    store = SQLiteDomainStore(tmp_path / "report.db")
    counts = Counter()
    target = None
    reference = None
    original = DomainTransaction.append_diagnosis_event

    def interrupt(tx, case, sequence, event):
        original(tx, case, sequence, event)
        if event["kind"] == "closed" and event.get("outcome") == "REPORTED":
            raise RuntimeError("injected transaction failure")

    def respond(ctx):
        nonlocal target, reference
        role = ctx["capability"]
        counts[role] += 1
        n = counts[role]
        feedback = ctx["workbench"]["feedback"]
        if role == GDA:
            if n == 1:
                append_observation(store)
                return [
                    INSPECT,
                    (
                        "propose_hypotheses",
                        {
                            "hypotheses": [
                                {
                                    "mechanism": "The state is closed.",
                                    "rationale": "Check evidence.",
                                    "fault_targets": ["EXAMPLE"],
                                }
                            ]
                        },
                    ),
                ]
            if n == 2:
                [target] = feedback[-1]["result"]["hypotheses"]
                return [
                    (
                        "request",
                        {
                            "receiver": HVA,
                            "content": "Review the supplied version.",
                            "references": [target],
                        },
                    ),
                    WAIT,
                ]
            if n == 3:
                assert ctx["events"][0]["message"]["references"] == [reference]
                [item] = ctx["workbench"]["evaluations"]
                assert item["ref"] == reference and item["target_ref"] == target
                return [proposal(target, [reference])]
            if n == 4:
                return [
                    (
                        "finish",
                        {
                            "content": "Closed state confirmed.",
                            "references": [feedback[0]["result"], reference],
                        },
                    )
                ]
            raise AssertionError(feedback)
        if n == 1:
            return [INSPECT]
        if n == 2:
            evaluate = {
                "target_ref": target,
                "coverage": "FULL_MECHANISM",
                "verdict": "SUPPORTED",
                "references": [FACT],
                "content": "The closed state explains this symptom.",
            }
            def assess(**overrides):
                return {"request_id": ctx["inbound"][0], "evaluation": evaluate | overrides}

            reject = {
                "forged_citation": (
                    "report",
                    {"request_id": ctx["inbound"][0], "content": "Forged.", "references": ["v:no"]},
                ),
                "status_without_evaluation": (
                    "report",
                    {"request_id": ctx["inbound"][0], "content": "SUPPORTED"},
                ),
                "wrong_target": ("evaluate_independently", assess(target_ref="hyp:no@1")),
                "claim_without_evidence": (
                    "evaluate_independently",
                    assess(references=["claim:unknown@1"]),
                ),
                "unsupported_basis": ("evaluate_independently", assess(references=[])),
                "metadata_spoof": (
                    "evaluate_independently",
                    assess(request_id=ctx["inbound"][0]),
                ),
                "unversioned_target": (
                    "evaluate_independently",
                    assess(target_ref=target.split("@")[0]),
                ),
            }.get(scenario)
            return ([reject] if reject else []) + [("evaluate_independently", assess())]
        if n == 3:
            if scenario != "commit_failed":
                assert feedback[0]["outcome"] == "REJECTED", feedback
            reference = feedback[-1]["result"]["evaluation_ref"]
            return [
                (
                    "report",
                    {
                        "request_id": ctx["inbound"][0],
                        "content": "Reviewed.",
                        "references": [reference],
                    },
                ),
                WAIT,
            ]
        raise AssertionError(feedback)

    if scenario == "commit_failed":
        monkeypatch.setattr(DomainTransaction, "append_diagnosis_event", interrupt)
        with pytest.raises(RuntimeError, match="injected transaction failure"):
            await diagnose(store, monkeypatch, respond)
        with store.transaction(write=False) as tx:
            assert tx.get(CASE).status == CaseStatus.RUNNING
            assert len(tx.relations(CASE)) == 1
            assert not [e for e in tx.diagnosis_events(CASE) if e["kind"] == "closed"]
            assert (
                len([e for e in tx.diagnosis_events(CASE) if e["kind"] == "independent_evaluation"])
                == 1
            )
        return
    result, wires = await diagnose(store, monkeypatch, respond)
    assert result.status == CaseStatus.COMPLETED
    assert all(w["inbound"] for w in wires if w["capability"] == HVA)
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        assert len([e for e in log if e["kind"] == "closed"]) == 1
        assert [r["ref"] for r in log if r["kind"] == "independent_evaluation"] == [reference]
        assert tx.budget(CASE)[1].used[BudgetResource.LLM_CALL] == len(wires)


async def test_accepted_open_goal_with_no_read_budget_is_blocked_without_handoff(
    tmp_path,
    monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "limits.db")
    seen = Counter()

    def respond(ctx):
        cap = ctx["capability"]
        seen[cap] += 1
        if cap == GDA:
            return (
                [("request", {"receiver": HVA, "content": "Check evidence."}), WAIT]
                if seen[cap] == 1
                else [WAIT]
            )
        if seen[cap] == 1:
            append_observation(store)
            return [INSPECT]
        assert ctx["workbench"]["feedback"][0]["reason_code"] == "BUDGET_EXHAUSTED"
        return [
            (
                "report",
                {
                    "request_id": ctx["inbound"][0],
                    "content": "The evidence access limit blocked this review.",
                },
            ),
            WAIT,
        ]

    result, _ = await diagnose(
        store,
        monkeypatch,
        respond,
        quotas={
            BudgetResource.NETWORK_READ: 0,
            BudgetResource.EVIDENCE_ACCESS: 0,
        },
    )
    assert result.diagnosis_result is None
    with store.transaction(write=False) as tx:
        assert not tx.handoff_count(CASE)
        assert not any(e["kind"] == "independent_evaluation" for e in tx.diagnosis_events(CASE))
        assert tx.budget(CASE)[1].used.get(BudgetResource.EVIDENCE_ACCESS, 0) == 0


@pytest.mark.parametrize(
    ("retired_gda", "retired_hva"),
    [
        ("claim", "submit_verification_update"),
        ("submit_reasoning_update", "submit_verification_update"),
        ("verify_formal", "check_claims"),
        ("external_analysis", "batfish_analysis"),
    ],
)
async def test_retired_tools_are_unavailable_even_when_named_in_a_native_reply(
    tmp_path,
    monkeypatch,
    retired_gda,
    retired_hva,
):
    menus = []
    store = SQLiteDomainStore(tmp_path / "rejected.db")
    turns = Counter()

    def respond(ctx):
        cap = ctx["capability"]
        turns[cap] += 1
        if turns[cap] == 1:
            return [(retired_gda if cap == GDA else retired_hva, {})]
        if turns[cap] == 2:
            assert ctx["workbench"]["feedback"][0]["outcome"] == "REJECTED"
            if cap == HVA:
                return [
                    (
                        "report",
                        {
                            "request_id": ctx["inbound"][0],
                            "content": "Not a formal validation request.",
                        },
                    ),
                    WAIT,
                ]
            return [("request", {"receiver": HVA, "content": "Read-only question."}), WAIT]
        return [WAIT]

    result, _ = await diagnose(store, monkeypatch, respond, menus=menus)
    assert turns[HVA] == 2 and result.diagnosis_result is None
    for exposed in menus:
        assert not {retired_gda, retired_hva, "apply_config", "verify", "respond"} & exposed
        assert {"request", "inform", "report", "handoff"} <= exposed
        assert not {name for name in exposed if "batfish" in name or "external_analysis" in name}
    with store.transaction(write=False) as tx:
        assert not tx.observations(CASE)
        assert not any(e["kind"] == "cognition_committed" for e in tx.diagnosis_events(CASE))


def test_legacy_repair_cli_is_rejected_before_opening_a_database(tmp_path):
    from anthill.entrypoints.cli import build_parser

    path = tmp_path / "unused.sqlite3"
    with pytest.raises(SystemExit) as error:
        build_parser().parse_args(["repair", "--state-db", str(path)])
    assert error.value.code == 2
    assert not path.exists()
