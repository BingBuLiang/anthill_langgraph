"""Report reference revocation, distinct from REPORT submission and acknowledgment."""

import json
from collections import Counter

import pytest
from test_interaction_history_completion import suspended_verifier
from test_runtime_evaluation import (
    CANDIDATE, CASE, FACT, GDA, HVA, WAIT, append_observation, diagnose, stored_pin,
)

from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore


@pytest.mark.parametrize("revoked", (False, True))
async def test_report_ref_revalidated_for_its_actual_recipient(tmp_path, monkeypatch, revoked):
    store = SQLiteDomainStore(tmp_path / "report.db")
    counts = Counter()
    expected, submitted = [], []
    private = "Confidential detail from the checked record."
    enqueue = DomainTransaction.enqueue

    def after_enqueue(tx, case_id, actor, sequence):
        enqueue(tx, case_id, actor, sequence)
        if not revoked:
            return
        item = next(e for seq, e in tx.pending(case_id, actor) if seq == sequence)
        message = tx.message(case_id, item["message_id"]) if "message_id" in item else {}
        if message.get("primitive") == "REPORT":
            tx.record(case_id, kind="runtime_epochs",config_epoch="withdrawn",state_epoch="changed")

    monkeypatch.setattr(DomainTransaction, "enqueue", after_enqueue)

    def respond(ctx):
        cap = ctx["capability"]
        counts[cap] += 1
        if cap == GDA:
            if counts[cap] == 1:
                return [CANDIDATE]
            if counts[cap] == 2:
                return [("request", {"receiver": HVA, "hypothesis": "H1", "instruction": "Read the state record."}), WAIT]
            return [WAIT]
        assert cap == HVA
        if counts[cap] == 1:
            append_observation(store)
            return [("record_evidence", {"observation_id":"O1", "line_ranges": [[1,1]]})]
        if counts[cap] == 2:
            return [("record_claims", {"claims": [{"name": "state", "statement": "Observed state.", "sources": [FACT]}]})]
        [pin] = ctx["projection"]["feedback"][0]["result"]["claims"]
        expected.append(pin)
        return [("report", {
            "request_id": ctx["inbound"][0], "coverage": "PARTIAL", "verdict": "PROVISIONAL", "reason": private, "references": [pin],
        }), WAIT]

    _, wires = await diagnose(store, monkeypatch, respond, submitted=submitted)
    [report] = [item for wire in wires if wire["capability"] == GDA for item in wire["events"]
                if item.get("message", {}).get("primitive") == "REPORT"]
    message = report["message"]
    with store.transaction(write=False) as tx:
        original = tx.message(CASE, message["message_id"])
        assert expected == ["C1@1"]
        assert original["references"] == [stored_pin(store, expected[0])]
        assert original["reason"] == private
        recipient_inputs = [json.dumps(wire) for ctx, wire in zip(wires, submitted, strict=True)
                            if ctx["capability"] == GDA]
        assert any(private in wire for wire in recipient_inputs) == (not revoked)
        assert message.get("body_withheld", False) == revoked
        assert message["references"] == ([] if revoked else expected)
        assert message.get("references_withheld", False) == revoked
        assert any(seq == report["sequence"] for seq, _ in tx.confirmed(CASE, message["receiver"]))
        assert not tx.relations(CASE)


async def test_plaintext_without_citations_does_not_bypass_recipient_policy(tmp_path, monkeypatch):
    from anthill.host import runtime

    store = SQLiteDomainStore(tmp_path / "plain.db")
    original = runtime.runtime_hooks
    private = "Private notification for an unauthorized recipient."
    wires = []

    verifier = None

    def restrict(**kwargs):
        hooks = original(**kwargs)
        authorize = hooks["authorize"]

        def policy(tx, case_id, actor, op, target):
            if op == "receive" and actor == verifier and target == tx.execution(case_id)[0]:
                return False
            return authorize(tx, case_id, actor, op, target)

        return {**hooks, "authorize": policy}

    monkeypatch.setattr(runtime, "runtime_hooks", restrict)

    def respond(ctx):
        nonlocal verifier
        assert ctx["capability"] == GDA
        if len(wires) == 1:
            verifier = suspended_verifier(store)
            return [("inform", {"receiver": HVA, "note": private}), WAIT]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    with store.transaction(write=False) as tx:
        [event] = [e for e in tx.diagnosis_events(CASE) if e.get("name") == "inform"]
        assert event["reason_code"] == "POLICY_DENIED"
        assert "message_id" not in event
        assert not tx.pending(CASE, verifier)
        assert not tx.relations(CASE)


async def test_revoked_body_is_absent_from_history_and_explicit_recall(tmp_path, monkeypatch):
    from test_interaction_history_completion import historical_messages, recall
    from test_runtime_evaluation import RECORD_SAMPLE, feedback_from_wire

    store = SQLiteDomainStore(tmp_path / "recall.db")
    private = "The previously observed state is confidential."
    wires, turns = [], Counter()
    request = None

    def respond(ctx):
        nonlocal request
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == GDA:
            if n == 1:
                append_observation(store)
                return [RECORD_SAMPLE]
            if n == 2:
                suspended_verifier(store)
                return [("inform", {"receiver": HVA, "note": private, "references": [FACT]}), WAIT]
            return [WAIT]
        if n == 1:
            request = ctx["events"][0]["message"]["message_id"]
            assert ctx["events"][0]["message"]["note"] == private
            return [recall(request)]
        if n == 2:
            assert historical_messages(wires[-1])[0]["note"] == private
            with store.transaction() as tx:
                tx.record(CASE,kind="runtime_epochs",config_epoch="withdrawn",state_epoch="state")
            return [recall(request)]
        assert private not in json.dumps(wires[-1])
        [old] = historical_messages(wires[-1])
        assert old["body_withheld"] and "note" not in old
        [feedback] = feedback_from_wire(ctx, wires[-1])
        assert feedback["result"]["messages"] == [old]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    assert turns[HVA] == 3
    with store.transaction(write=False) as tx:
        assert tx.message(CASE, request)["note"] == private
