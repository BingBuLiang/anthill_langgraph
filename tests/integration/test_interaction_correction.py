"""Correction through actual SDK tool messages and SQLite recovery."""

import json
from collections import Counter

from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import (
    CASE, FACT, GDA, HVA, RECORD_SAMPLE, WAIT, append_observation, diagnose, inconclusive, proposal,
)

from anthill.case.records import CaseStatus
from anthill.context.history import _public_action
from anthill.host.history import formal_reports
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.tools import recover_cognition


async def test_owner_reassessment_same_version(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "review.db")
    wires = []
    turns = Counter()
    targets, reports, claims = [], [], []
    record = ("update_hypothesis", {"hypotheses": [
        {"mechanism": "Closed state blocks operation.", "fault_targets": ["EXAMPLE"]},
    ]})
    correction = ("retract_relation", {"relation_ref": "rel:2", "reason": "Wrong target."})

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        view = ctx["projection"]
        feedback = view["feedback"]
        if actor == HVA:
            if n == 1:
                return [RECORD_SAMPLE]
            if n == 2:
                assert view["evidence_index"][0]["referenceable"]
                return [("update_claim", {"claims": [{
                    "statement": "Other check passed.", "sources": [FACT],
                    "relations": [{"target": targets[0], "relation": "REFUTES",
                                   "reason": "Alternative excluded."}],
                }]})]
            if n == 3:
                claims.extend(feedback[0]["claims"])
            if n == 4:
                assert "rel:2" in ctx["events"][0]["message"]["instruction"]
                return [correction, correction]
            if n == 5:
                assert [item["status"] for item in feedback] == ["RETRACTED", "UNCHANGED"]
                assert [e["ref"] for e in view["cognition"]["relations"]] == ["rel:1"]
            assert n in (3, 5)
            return [("report", {
                "request_id": ctx["inbound"][0], "coverage": "FULL_MECHANISM",
                "verdict": "SUPPORTED", "references": claims, "reason": "Observed closed state.",
            }), WAIT]
        assert actor == GDA
        reports.extend(e["message"]["message_id"] for e in ctx["events"]
                       if "verdict" in e.get("message", {}))
        if n == 1:
            append_observation(store)
            return [record, RECORD_SAMPLE]
        if n == 2:
            targets.extend(row["ref"] for row in feedback[0]["hypotheses"])
            return [record, RECORD_SAMPLE, ("update_hypothesis", {"hypotheses": [
                {"mechanism": "Oversized input.", "sources": [FACT] * 18},
            ]}), ("update_hypothesis", {"hypotheses": [{
                "ref": targets[0], "mechanism": "Closed state blocks operation.",
            }]})]
        if n == 3:
            duplicate, evidence, invalid, revision = feedback
            issue = next(issue for issue in invalid["errors"]
                         if issue["path"] == "hypotheses[0].sources")
            assert invalid["status"] == "FAILED"
            assert "at most 8" in issue["message"] and "18" in issue["message"]
            assert duplicate["status"] == "UNCHANGED"
            assert [row["ref"] for row in duplicate["hypotheses"]] == targets
            assert "already exists" in duplicate["hypotheses"][0]["message"]
            assert evidence["result"]["status"] == "UNCHANGED" and evidence["result"]["evidence_refs"] == [FACT]
            assert revision["status"] == "UNCHANGED"
            assert revision["hypotheses"] == [{"outcome": "UNCHANGED", "ref": targets[0]}]
            return [("request", {"receiver": HVA, "hypothesis": targets[0]}), WAIT]
        if n == 4:
            return [proposal(targets[0], reports)]
        if n == 5:
            [issue] = feedback[0]["result"]["errors"]
            assert issue["code"] == "RCA_CONTESTED_MECHANISM" and issue["field"] == "hypothesis"
            with store.transaction(write=False) as tx:
                [verifier] = [key for key, row in tx.instances(CASE).items()
                              if row["capability"] == HVA]
            assert issue["conflicts"] == [{
                "relation_ref": "rel:2", "source": claims[0], "target": targets[0],
                "owner_role": HVA, "owned_by_you": False, "relation": "REFUTES",
            }]
            # Inspect both copies on the next serialized SDK request.
            [wire] = [json.loads(m["content"]) for m in wires[-1]["messages"]
                      if m["role"] == "tool" and m["tool_call_id"] == feedback[0]["native_tool_call_id"]
                      and "RCA_CONTESTED_MECHANISM" in m["content"]]
            assert wire["detail"][0]["conflicts"] == issue["conflicts"]
            assert wire["result"]["errors"][0]["conflicts"] == issue["conflicts"]
            assert "Only the creator" in issue["guidance"]
            assert json.dumps(verifier) not in json.dumps(wire)
            return [correction]
        if n == 6:
            assert feedback[0]["status"] == "FAILED"
            assert "originating" in feedback[0]["message"]
            return [("request", {"receiver": HVA, "hypothesis": targets[0],
                                 "instruction": "Review rel:2 independently."}), WAIT]
        if n == 7:
            assert len(reports) == 2
            return [proposal(targets[0], ["m:missing"]), proposal(targets[0], reports)]
        assert n == 8
        assert feedback[0]["outcome"] == "REJECTED"
        assert feedback[1]["result"] == "R1"
        return [("finish_diagnosis", {"results": ["R1"]})]

    result, _ = await diagnose(store, monkeypatch, respond, submitted=wires)
    assert result.diagnosis_result
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        assert tx.get(CASE).status == CaseStatus.COMPLETED
        state = recover_cognition(tx, CASE)["T0"]
        [event] = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "relation_retracted"]
        assert (tx.instances(CASE)[event["actor"]]["capability"], event["reason"]) == (HVA, "Wrong target.")
        [edge] = [r for r in state.relations if r.ref == event["relation_ref"]]
        assert edge.producer.instance_handle == event["actor"]
        [rejection] = [e for e in tx.diagnosis_events(CASE)
                       if e.get("reason_code") == "RCA_CONTESTED_MECHANISM" and e["kind"] == "action"]
        [replayed] = _public_action(rejection)["detail"][0]["conflicts"]
        assert replayed["owner_role"] == HVA and replayed["owned_by_you"] is False
        assert rejection["detail"][0]["conflicts"][0]["owner"] == edge.producer.instance_handle
        assert state.retracted == {state.relation_ids()["rel:2"]} == {event["relation_ref"]}
        assert len(state.relations) == 2 and len(state.active_relations) == 1
        assert len(state.claims) == len(state.hypothesis_refs) == len(tx.spans(CASE)) == 1
        assert [r["message_id"] for r in formal_reports(tx, CASE)] == reports


async def test_same_role_does_not_grant_relation_ownership(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "siblings.db")
    workers = {}
    turns = Counter()

    def retract(ref):
        return "retract_relation", {"relation_ref": ref, "reason": "Wrong source."}

    def respond(ctx):
        actor = ctx["instance_handle"]
        turns[actor] += 1
        n = turns[actor]
        feedback = ctx["projection"]["feedback"]
        if ctx["capability"] == GDA:
            if n == 1:
                append_observation(store)
                return [("update_hypothesis", hypotheses(2)[1])]
            if n in (2, 3):
                return [request(f"H{n - 1}", "Review."), WAIT]
            return [WAIT]
        assert ctx["capability"] == HVA
        [rid] = ctx["inbound"]
        workers[rid] = actor
        if rid == "Q1":
            if n == 1:
                return [RECORD_SAMPLE]
            if n == 2:
                return [("update_claim", {"claims": [{"statement": "Closed.", "sources": [FACT]}]})]
        elif n == 1:
            assert workers["Q1"] != actor
            assert "rel:1" in {r["ref"] for r in ctx["projection"]["cognition"]["relations"]}
            return [retract("rel:1"), retract("rel:999")]
        else:
            assert [f["status"] for f in feedback] == ["FAILED", "FAILED"]
            assert "Only the originating" in feedback[0]["message"]
            assert "rel:1" in feedback[0]["message"]
            assert "rel:999 is not a delivered relation" in feedback[1]["message"]
            assert workers["Q1"] not in json.dumps(feedback)
        return [inconclusive(rid, "Insufficient evidence."), WAIT]

    await diagnose(store, monkeypatch, respond)
    assert turns[workers["Q2"]] == 2
    with store.transaction(write=False) as tx:
        [edge] = recover_cognition(tx, CASE)["T0"].active_relations
        assert edge.producer.instance_handle == workers["Q1"]
        assert not any(e["kind"] == "relation_retracted" for e in tx.diagnosis_events(CASE))


def test_conflict_projection_uses_exact_actor_and_preserves_legacy_visibility():
    own = {"relation_ref": "rel:1", "owner": "A1", "owner_role": HVA}
    sibling = {"relation_ref": "rel:2", "owner": "A2", "owner_role": HVA}
    legacy = {"relation_ref": "rel:3", "owner": "A1"}
    withheld = {"relation": "REFUTES", "target": "hyp:a@1", "withheld": True}
    issue = {"conflicts": [own, sibling, legacy, withheld]}
    event = {"name": "finish_diagnosis", "actor": "A1", "outcome": "REJECTED",
             "reason_code": "RCA_CONTESTED_MECHANISM", "detail": [issue],
             "result": {"errors": [issue]}}
    public = _public_action(event)
    assert public["detail"] == public["result"]["errors"] == [{"conflicts": [
        {"relation_ref": "rel:1", "owner_role": HVA, "owned_by_you": True},
        {"relation_ref": "rel:2", "owner_role": HVA, "owned_by_you": False},
        {"relation_ref": "rel:3", "owned_by_you": True},
        withheld,
    ]}]
    assert [row["owner"] for row in issue["conflicts"][:3]] == ["A1", "A2", "A1"]
