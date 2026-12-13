"""Report reference revocation, distinct from REPORT submission and acknowledgment."""

from collections import Counter
from datetime import UTC, datetime

import pytest
from test_runtime_evaluation import CASE, FACT, GDA, HVA, WAIT, append_observation, diagnose

from anthill.evidence.ledger import EvidenceInvalidation, InvalidationKind
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore


@pytest.mark.parametrize("revoked", (False, True))
async def test_report_ref_revalidated_for_its_actual_recipient(tmp_path, monkeypatch, revoked):
    store = SQLiteDomainStore(tmp_path / "report.db")
    counts = Counter()
    expected = []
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
            "request_id": ctx["inbound"][0], "content": "Read the state.", "references": [pin],
        }), WAIT]

    _, wires = await diagnose(store, monkeypatch, respond)
    [report] = [item for wire in wires if wire["capability"] == GDA for item in wire["events"]
                if item.get("message", {}).get("primitive") == "REPORT"]
    message = report["message"]
    with store.transaction(write=False) as tx:
        original = tx.message(CASE, message["message_id"])
        assert original["references"] == expected
        assert message["references"] == ([] if revoked else expected)
        assert message.get("references_withheld", False) == revoked
        assert any(seq == report["sequence"] for seq, _ in tx.confirmed(CASE, message["receiver"]))
        assert not tx.relations(CASE)
