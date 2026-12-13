"""An invalid REPORT does not retract previous ECH work or weaken the domain boundary."""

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
)
from test_runtime_p2a import ABSTAIN, PROPOSE, finish

from anthill.case.records import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.epistemic_state import EpistemicState


@pytest.mark.parametrize("with_prior", [False, True])
async def test_report_rejects_inline_judgments_and_preserves_committed_work(
    tmp_path,
    monkeypatch,
    with_prior,
):
    store = SQLiteDomainStore(tmp_path / "inline.db")
    counts = Counter()

    def respond(ctx):
        cap = ctx["capability"]
        counts[cap] += 1
        items = ctx["workbench"]["feedback"]
        if cap == GDA:
            if counts[GDA] == 1:
                return [("request", {"receiver": HVA, "content": "Summarize this record."}), WAIT]
            if counts[GDA] == 2:
                assert ctx["events"][0]["message"]["content"] == "Corrected ordinary report."
                return [ABSTAIN]
            return [finish(items)]
        if counts[HVA] == 1:
            prior = (
                "submit_claims",
                {
                    "claims": [
                        {
                            "ref": "local:state",
                            "statement": "One sample was available.",
                        }
                    ]
                },
            )
            invalid = (
                "report",
                {
                    "request_id": ctx["inbound"][0],
                    "content": "Inline judgment.",
                    "verdict": "SUPPORTED",
                    "coverage": "FULL_MECHANISM",
                },
            )
            return ([prior] if with_prior else []) + [invalid]
        assert ctx["inbound"] and items[-1]["reason_code"] == "INVALID_ACTION", items
        assert items[-1]["ordinal"] == int(with_prior)
        if with_prior:
            assert items[0]["outcome"] == "EXECUTED"
        return [("report", {"request_id": ctx["inbound"][0], "content": "Corrected ordinary report."}), WAIT]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert result.status == CaseStatus.ABSTAINED and counts[HVA] == 2
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        assert not [e for e in events if e["kind"] == "independent_evaluation"]
        assert len(EpistemicState.from_events(CASE, events).claims) == int(with_prior)


@pytest.mark.parametrize("explicit_link", [True, False])
async def test_report_preserves_explicit_relation_without_inferred_edges(
    tmp_path,
    monkeypatch,
    explicit_link,
):
    store = SQLiteDomainStore(tmp_path / "relations.db")
    counts = Counter()
    target = verifier = None

    def respond(ctx):
        nonlocal target, verifier
        role = ctx["capability"]
        counts[role] += 1
        n = counts[role]
        items = ctx["workbench"]["feedback"]
        if role == GDA:
            if n == 1:
                append_observation(store)
                return [PROPOSE]
            if n == 2:
                [target] = items[0]["result"]["hypotheses"]
                return [
                    (
                        "request",
                        {"receiver": HVA, "content": "Check the state.", "references": [target]},
                    ),
                    WAIT,
                ]
            if n == 3:
                assert ctx["events"][0]["message"]["references"]
                return [ABSTAIN]
            return [finish(items)]
        if n == 1:
            verifier = ctx["instance_handle"]
            return [INSPECT]
        if n == 2:
            relation = (
                "submit_claims",
                {
                    "relations": [
                        {
                            "source_ref": FACT,
                            "target_ref": target,
                            "relation": "SUPPORTS",
                            "reason": "This record shows the state.",
                        }
                    ]
                },
            )
            invalid = (
                "evaluate_independently",
                {
                    "request_id": ctx["inbound"][0],
                    "evaluation": {
                        "target_ref": target,
                        "coverage": "FULL_MECHANISM",
                        "verdict": "GUESS",
                        "references": [FACT],
                        "content": "An invalid verdict.",
                    },
                },
            )
            return ([relation] if explicit_link else []) + [invalid]
        if n == 3:
            rejected = items[-1]
            assert rejected["outcome"] == "REJECTED" and rejected["ordinal"] == int(explicit_link)
            [issue] = rejected["detail"]
            assert issue["error_type"] == "literal_error"
            assert issue["field_path"] == "evaluation.verdict"
            assert "UNDETERMINED" in issue["message"]
            if explicit_link:
                assert items[0]["outcome"] == "EXECUTED", items
            return [
                (
                    "evaluate_independently",
                    {
                        "request_id": ctx["inbound"][0],
                        "evaluation": {
                            "target_ref": target,
                            "coverage": "PARTIAL",
                            "verdict": "SUPPORTED",
                            "references": [FACT],
                            "content": "Only the closed state is established.",
                        },
                    },
                )
            ]
        return [
            (
                "report",
                {
                    "request_id": ctx["inbound"][0],
                    "content": "The state was checked.",
                    "references": [items[0]["result"]["evaluation_ref"]],
                },
            ),
            WAIT,
        ]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert result.status is CaseStatus.ABSTAINED and counts[HVA] == 4
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        assert len([e for e in events if e["kind"] == "independent_evaluation"]) == 1
        graph = EpistemicState.from_events(CASE, events)
        if explicit_link:
            [edge] = graph.relations.values()
            assert edge.source.ref == FACT and edge.target.ref == target.partition("@")[0]
            assert edge.relation == "SUPPORTS" and edge.producer.instance_handle == verifier
        else:
            assert not graph.relations
