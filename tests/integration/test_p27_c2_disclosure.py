"""Report reference revocation, distinct from REPORT submission and acknowledgment."""

from collections import Counter
import json
from datetime import UTC, datetime

import pytest
from test_runtime_evaluation import CASE, FACT, GDA, HVA, WAIT, append_observation, diagnose

from anthill.evidence.ledger import EvidenceInvalidation, InvalidationKind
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
            tx.append_invalidation(case_id, EvidenceInvalidation(
                evidence_id=FACT, kind=InvalidationKind.RELIABILITY,
                reason="Offline source revoked after REPORT submission.",
                recorded_at=datetime.now(UTC),
            ))

    monkeypatch.setattr(DomainTransaction, "enqueue", after_enqueue)

    def respond(ctx):
        cap = ctx["capability"]
        counts[cap] += 1
        if cap == GDA:
            if counts[cap] == 1:
                return [("request", {"receiver": HVA, "content": "Read the state record."}), WAIT]
            return [WAIT]
        assert cap == HVA
        if counts[cap] == 1:
            append_observation(store)
            return [("inspect_evidence", {"ref": FACT})]
        [pin] = [ref for ref in ctx["workbench"]["material_refs"] if ref.startswith(FACT + "@")]
        expected.append(pin)
        return [("report", {
            "request_id": ctx["inbound"][0], "content": private, "references": [pin],
        }), WAIT]

    _, wires = await diagnose(store, monkeypatch, respond, submitted=submitted)
    [report] = [item for wire in wires if wire["capability"] == GDA for item in wire["events"]
                if item.get("message", {}).get("primitive") == "REPORT"]
    message = report["message"]
    with store.transaction(write=False) as tx:
        original = tx.message(CASE, message["message_id"])
        assert original["references"] == expected and original["content"] == private
        recipient_inputs = [json.dumps(wire) for ctx, wire in zip(wires, submitted, strict=True)
                            if ctx["capability"] == GDA]
        assert any(private in wire for wire in recipient_inputs) == (not revoked)
        assert message.get("body_withheld", False) == revoked
        assert message["references"] == ([] if revoked else expected)
        assert message.get("references_withheld", False) == revoked
        assert any(seq == report["sequence"] for seq, _ in tx.confirmed(CASE, message["receiver"]))
        assert not tx.relations(CASE)


async def test_plaintext_without_citations_does_not_bypass_recipient_policy(tmp_path, monkeypatch):
    from anthill.case import lifecycle

    store = SQLiteDomainStore(tmp_path / "plain.db")
    original = lifecycle.runtime_hooks
    private = "Private notification for an unauthorized recipient."
    wires = []

    def restrict(**kwargs):
        hooks = original(**kwargs)
        authorize = hooks["authorize"]

        def policy(tx, case_id, actor, op, target):
            if op == "receive" and actor == HVA and target == GDA:
                return False
            return authorize(tx, case_id, actor, op, target)

        return {**hooks, "authorize": policy}

    monkeypatch.setattr(lifecycle, "runtime_hooks", restrict)

    def respond(ctx):
        assert ctx["capability"] == GDA
        if len(wires) == 1:
            return [("inform", {"receiver": HVA, "content": private}), WAIT]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    with store.transaction(write=False) as tx:
        [event] = [e for e in tx.diagnosis_events(CASE) if e.get("name") == "inform"]
        assert event["reason_code"] == "POLICY_DENIED"
        assert "message_id" not in event
        assert not tx.pending(CASE, HVA)
        assert not tx.relations(CASE)


@pytest.mark.parametrize("workbench", [False, True])
async def test_revoked_body_is_absent_from_history_and_explicit_recall(tmp_path, monkeypatch, workbench):
    from test_interaction_history_completion import historical_messages, recall
    from test_runtime_evaluation import INSPECT, feedback_from_wire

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
                return [INSPECT]
            if n == 2:
                return [("request", {"receiver": HVA, "content": private, "references": [FACT]}), WAIT]
            return [WAIT]
        if n == 1:
            [request] = ctx["inbound"]
            assert ctx["events"][0]["message"]["content"] == private
            return [recall(request)]
        if n == 2:
            assert historical_messages(wires[-1])[0]["content"] == private
            with store.transaction() as tx:
                tx.mark_evidence_invalid(CASE, FACT, "The cited source is withdrawn.")
            return [recall(request)]
        assert private not in json.dumps(wires[-1])
        [old] = historical_messages(wires[-1])
        assert old["body_withheld"] and "content" not in old
        [feedback] = feedback_from_wire(ctx, wires[-1])
        assert feedback["result"]["messages"] == [old]
        return [("report", {"request_id": request, "content": "Source unavailable."}), WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires, workbench_enabled=workbench)
    assert turns[HVA] == 3
    with store.transaction(write=False) as tx:
        assert tx.message(CASE, request)["content"] == private
