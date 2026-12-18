"""Correction through actual SDK tool messages and SQLite recovery."""

from collections import Counter

from test_runtime_evaluation import (
    CASE, FACT, GDA, HVA, RECORD_SAMPLE, WAIT, append_observation, diagnose, proposal,
)

from anthill.case.records import CaseStatus
from anthill.host.history import formal_reports
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.tools import recover_cognition


async def test_owner_reassessment_same_version(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "review.db")
    turns = Counter()
    targets, reports, claims = [], [], []
    record = ("record_hypotheses", {"hypotheses": [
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
                return [("record_claims", {"claims": [{
                    "statement": "Other check passed.", "sources": [FACT],
                    "refutes": [{"target": targets[0], "reason": "Alternative excluded."}],
                }]})]
            if n == 3:
                claims.extend(feedback[0]["result"]["claims"])
            if n == 4:
                assert "rel:2" in ctx["events"][0]["message"]["instruction"]
                return [correction, correction]
            if n == 5:
                assert [item["result"]["status"] for item in feedback] == ["RETRACTED", "UNCHANGED"]
                assert all(not item["result"]["active"] for item in feedback)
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
            targets.extend(feedback[0]["result"]["hypotheses"])
            return [record, RECORD_SAMPLE, ("record_hypotheses", {"hypotheses": [
                {"mechanism": "Oversized input.", "sources": [FACT] * 18},
            ]}), ("revise_hypothesis", {
                "ref": targets[0], "mechanism": "Closed state blocks operation.",
            })]
        if n == 3:
            duplicate, evidence, invalid, revision = [item["result"] for item in feedback]
            [issue] = invalid["errors"]
            assert issue["field"] == "hypotheses[0].sources"
            assert "at most 8" in issue["guidance"] and "18" in issue["guidance"]
            assert duplicate["hypotheses"] == targets and "Already recorded" in duplicate["message"]
            assert evidence["status"] == "UNCHANGED" and evidence["evidence_refs"] == [FACT]
            assert revision["status"] == "UNCHANGED" and revision["current"] == targets[0]
            assert "No new version" in revision["message"]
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
                "owner": verifier, "relation": "REFUTES",
            }]
            return [correction]
        if n == 6:
            assert feedback[0]["reason_code"] == "RELATION_OWNER_REQUIRED"
            return [("request", {"receiver": HVA, "hypothesis": targets[0],
                                 "instruction": "Review rel:2 independently."}), WAIT]
        if n == 7:
            assert len(reports) == 2
            return [proposal(targets[0], ["m:missing"]), proposal(targets[0], reports)]
        assert n == 8
        assert feedback[0]["outcome"] == "REJECTED"
        assert feedback[1]["result"] == "R1"
        return [("finish_diagnosis", {"results": ["R1"]})]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert result.diagnosis_result
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        assert tx.get(CASE).status == CaseStatus.COMPLETED
        state = recover_cognition(tx, CASE)["T0"]
        [event] = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "relation_retracted"]
        assert (tx.instances(CASE)[event["actor"]]["capability"], event["reason"]) == (HVA, "Wrong target.")
        assert state.retracted == {state.relation_ids()["rel:2"]} == {event["relation_ref"]}
        assert len(state.relations) == 2 and len(state.active_relations) == 1
        assert len(state.claims) == len(state.hypothesis_refs) == len(tx.spans(CASE)) == 1
        assert [r["message_id"] for r in formal_reports(tx, CASE)] == reports
