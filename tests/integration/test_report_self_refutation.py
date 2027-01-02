"""Offline report admission through real tool receipts and SQLite transactions."""

import json
from collections import Counter

import pytest
from test_harness_topology import MASTER, VRRP, Offline, run
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import (
    CASE,
    FACT,
    GDA,
    HVA,
    RECORD_SAMPLE,
    WAIT,
    append_observation,
    diagnose,
)

from anthill.contracts.errors import ContractViolation
from anthill.host.history import formal_reports, material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.records import BoundRef, CognitionCommit, Producer, Relation
from anthill.reasoning.tools import recover_cognition


def report(coverage="FULL_MECHANISM", verdict="SUPPORTED", refs=("C1@1",)):
    return "report", {
        "request_id": "Q1", "coverage": coverage, "verdict": verdict,
        "references": list(refs), "reason": "Reviewed the closed state.",
    }


def claim(statement):
    return {"statement": statement, "sources": [FACT], "relations": [
        {"target": "H1@1", "relation": "REFUTES", "reason": "Conflicting snapshot."},
    ]}


async def run_review(store, monkeypatch, review):
    turns = Counter()

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == GDA:
            if n == 1:
                append_observation(store)
                return [hypotheses(1), RECORD_SAMPLE]
            if n == 2:
                return [request("H1@1", "Review."), WAIT]
            return [WAIT]
        assert role == HVA and ctx["inbound"] == ["Q1"]
        if n == 1:
            return [("read_evidence", {"evidence_id": FACT})]
        return review(n, ctx["projection"]["feedback"])

    await diagnose(store, monkeypatch, respond)


async def test_reject_self_refutations_and_correct_before_closing(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "review.db")

    def review(n, feedback):
        if n == 2:
            claims = [claim("First observation."), claim("Second observation.")]
            return [("update_claim", {"claims": claims})]
        if n == 3:
            assert feedback[0]["claims"] == ["C1@1", "C2@1"]
            return [report(refs=("C1@1", "C999@1")), WAIT]
        if n in (4, 5):
            rejection = feedback[0]
            assert rejection["outcome"] == "REJECTED"
            details = {row["field_path"]: row for row in rejection["detail"]}
            if n == 4:
                assert "references[1]" in details
            else:
                assert rejection["reason_code"] == "REPORT_SELF_REFUTATION_CONFLICT"
            issue = details["verdict"]
            assert "retract_relation" in issue["next_step"]
            assert {row["source"] for row in issue["conflicts"]} == {"C1@1", "C2@1"}
            assert all(row["target"] == "H1@1" and row["relation"] == "REFUTES"
                       for row in issue["conflicts"])
            with store.transaction(write=False) as tx:
                assert not list(formal_reports(tx, CASE))
                assert "Q1" in tx.relations(CASE)
            if n == 4:
                return [report(), WAIT]  # Omitting C2 does not remove the objection.
            return [("retract_relation", {"relation_ref": row["relation_ref"],
                                          "reason": "Wrong observation time."})
                    for row in issue["conflicts"]]
        assert n == 6
        assert [row["status"] for row in feedback] == ["RETRACTED", "RETRACTED"]
        return [report(), WAIT]

    await run_review(store, monkeypatch, review)
    with store.transaction(write=False) as tx:
        [accepted] = formal_reports(tx, CASE)
        assert accepted["verdict"] == "SUPPORTED" and not tx.relations(CASE)
        graph = recover_cognition(tx, CASE)["T0"]
        assert len(graph.claims) == len(graph.retracted) == 2
        assert [r.relation for r in graph.active_relations] == ["GROUNDS", "GROUNDS"]


@pytest.mark.parametrize("coverage,verdict", [
    ("PARTIAL", "SUPPORTED"), ("PARTIAL", "REFUTED"), ("PARTIAL", "UNDETERMINED"),
    ("FULL_MECHANISM", "REFUTED"), ("FULL_MECHANISM", "UNDETERMINED"),
])
async def test_keep_independent_assessment(tmp_path, monkeypatch, coverage, verdict):
    store = SQLiteDomainStore(tmp_path / "assessment.db")

    def review(n, feedback):
        if n == 2:
            return [("update_claim", {"claims": [claim("Observed conflict.")]})]
        assert n == 3
        return [report(coverage, verdict), WAIT]

    await run_review(store, monkeypatch, review)
    with store.transaction(write=False) as tx:
        [accepted] = formal_reports(tx, CASE)
        assert (accepted["coverage"], accepted["verdict"]) == (coverage, verdict)
        graph = recover_cognition(tx, CASE)["T0"]
        assert any(r.relation == "REFUTES" for r in graph.active_relations)


@pytest.mark.parametrize("before_report", [True, False])
async def test_other_verifier_objection_blocks_save_but_not_report(
    tmp_path, monkeypatch, before_report,
):
    store = SQLiteDomainStore(tmp_path / "independent.db")
    turns = Counter()

    def add_objection():
        # Seed a different verifier's objection to this exact version in the shared task.
        with store.transaction() as tx:
            graph = recover_cognition(tx, CASE)["T0"]
            sibling = tx.add_instance(
                CASE, HVA, task_id="T0", fingerprint="sibling", hypothesis_id="hyp:other",
            )
            tx.change_status(CASE, sibling, "RUNNING", "SUSPENDED")
            producer = Producer(instance_handle=sibling, role=HVA)
            edge = Relation(
                source=BoundRef(ref=FACT, version=FACT),
                target=BoundRef(ref=graph.communication_ids()["H1"], version=1),
                relation="REFUTES", reason="Opposing observation.", producer=producer,
            )
            commit = CognitionCommit(
                case_id=CASE, producer=producer, invocation="review",
                tool_call_id="counter", request_digest="edge", relations=(edge,),
            )
            tx.record(CASE, kind="cognition_committed", task_id="T0",
                      payload=commit.model_dump(mode="json"))

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == HVA:
            if n == 1:
                return [("read_evidence", {"evidence_id": FACT})]
            if n == 2:
                return [("update_claim", {"claims": [{"statement": "Closed.", "sources": [FACT]}]})]
            assert n == 3
            if before_report:
                add_objection()
            return [report(), WAIT]
        if n == 1:
            append_observation(store)
            return [hypotheses(1), RECORD_SAMPLE]
        if n == 2:
            return [("read_evidence", {"evidence_id": FACT})]
        if n == 3:
            return [request("H1@1", "Review."), WAIT]
        if n == 4:
            assert ctx["events"][0]["message"]["verdict"] == "SUPPORTED"
            if not before_report:
                add_objection()
            return [("save_diagnosis", {
                "kind": "CONCLUDE", "hypothesis": "H1@1", "summary": "Closed path.",
                "locations": [{"device": "EXAMPLE", "object": "path", "fault_kind": "OPERATIONAL",
                               "sources": [FACT]}],
            })]
        if n == 5:
            [failure] = ctx["projection"]["feedback"]
            assert failure["status"] == "FAILED"
            [error] = failure["errors"]
            assert error["path"] == "hypothesis" and "active REFUTES" in error["message"]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    assert turns[GDA] >= 5


async def test_native_rejection_delivers_only_acknowledged_relation(tmp_path, monkeypatch):
    original = Offline.run_session

    async def session(model, tools, prompt, charge):
        if tools.role != HVA:
            return await original(model, tools, prompt, charge)
        content = [{"type": "text", "text": prompt}]
        for i, (name, args) in enumerate([
            ("read_evidence", {"evidence_id": FACT}),
            ("update_claim", {"claims": [{"statement": "Master.", "sources": [FACT]}],
                              "relations": [{"source": FACT, "target": "H1@1",
                                             "relation": "REFUTES", "reason": "Counterexample."}]}),
            report(),
            ("retract_relation", {"relation_ref": "rel:2", "reason": "Wrong timeframe."}),
            report(),
        ]):
            wire = json.dumps({"messages": [{"role": "user", "content": content}]}).encode()
            if i == 3:
                tampered = wire.replace(b"rel:2", b"rel:1")
                with pytest.raises(ContractViolation, match="TOOL_RESULT_NOT_DELIVERED"):
                    await tools.invoke([(name, args, str(i))], 0, tampered)
                with tools.store.transaction(write=False) as tx:
                    pins = material_delivered(tx, CASE, tools.actor)
                    assert not any(r.startswith("rel:") for r in pins)
            result = await tools.invoke([(name, args, str(i))], 0, wire)
            if i == 2:
                assert result["reason_code"] == "REPORT_SELF_REFUTATION_CONFLICT"
                assert result["detail"][0]["conflicts"] == [
                    dict(source=FACT, target="H1@1", relation="REFUTES", relation_ref="rel:2")
                ]
                with tools.store.transaction(write=False) as tx:
                    pins = material_delivered(tx, CASE, tools.actor)
                    assert not any(r.startswith("rel:") for r in pins)
            if i == 3:
                assert result["status"] == "RETRACTED"
            text = json.dumps(result, ensure_ascii=False)
            content = [dict(type="tool_result", tool_use_id=str(i),
                            content=[dict(type="text", text=text)])]
        assert result["outcome"] == "ACCEPTED"
        model.actions[GDA] = []

    monkeypatch.setattr(Offline, "run_session", session)
    actions = {GDA: [
        ("record_evidence", dict(path="EXAMPLE/display_vrrp_verbose.txt", line_ranges=[[1, 3]])),
        hypotheses(1), request("H1@1", "Review."),
    ]}
    store, _ = await run(tmp_path, {"EXAMPLE": {VRRP: MASTER}}, actions, mode="disabled")
    with store.transaction(write=False) as tx:
        [accepted] = formal_reports(tx, CASE)
        graph = recover_cognition(tx, CASE)["T0"]
        assert graph.retracted == {graph.relation_ids()["rel:2"]}
        pins = material_delivered(tx, CASE, accepted["sender"])
        assert {r for r in pins if r.startswith("rel:")} == graph.retracted


async def test_superseded_claim_does_not_block_new_assessment(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "revision.db")

    def review(n, feedback):
        if n == 2:
            return [("update_claim", {"claims": [claim("Earlier snapshot.")]})]
        if n == 3:
            return [("update_claim", {"claims": [
                {"ref": "C1@1", "statement": "Snapshot is from another time.", "sources": [FACT]},
            ]})]
        assert n == 4 and feedback[0]["claims"] == ["C1@2"]
        return [report(refs=("C1@2",)), WAIT]

    await run_review(store, monkeypatch, review)
    with store.transaction(write=False) as tx:
        [accepted] = formal_reports(tx, CASE)
        assert accepted["verdict"] == "SUPPORTED"
        graph = recover_cognition(tx, CASE)["T0"]
        assert any(r.relation == "REFUTES" and r.source.version == 1 for r in graph.relations)


async def test_objection_to_prior_hypothesis_version_stays_on_that_version(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "version.db")
    turns = Counter()

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == GDA:
            if n == 1:
                append_observation(store)
                return [hypotheses(1), RECORD_SAMPLE]
            if n == 2:
                return [request("H1@1", "Review."), WAIT]
            if n == 3:
                return [("update_hypothesis", {"hypotheses": [
                    {"ref": "H1@1", "mechanism": "Closure blocks the revised path."},
                ]})]
            if n == 4:
                return [request("H1@2", "Review revised path."), WAIT]
            return [WAIT]
        if n == 1:
            return [("read_evidence", {"evidence_id": FACT})]
        if n == 2:
            return [("update_claim", {"claims": [claim("Old path excluded.")]})]
        if n == 3:
            return [report("PARTIAL", "REFUTED"), WAIT]
        assert n == 4 and ctx["inbound"] == ["Q2"]
        name, args = report()
        return [(name, dict(args, request_id="Q2")), WAIT]

    await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        first, second = formal_reports(tx, CASE)
        assert first["sender"] == second["sender"]
        assert first["hypothesis"].endswith("@1") and second["hypothesis"].endswith("@2")
        assert second["verdict"] == "SUPPORTED"
        graph = recover_cognition(tx, CASE)["T0"]
        [edge] = [r for r in graph.active_relations if r.relation == "REFUTES"]
        assert edge.target.version == 1
