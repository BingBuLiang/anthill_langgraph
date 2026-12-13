"""A committed REPORT remains authoritative even if the following execution checkpoint fails."""

import pytest
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose

from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore


async def test_hva_committed_report_survives_checkpoint_failure(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "hva.db")
    old = DomainTransaction.end_turn
    refs = []

    def stop_after_send(tx, case_id, turn):
        _, _, finished = tx.turn(case_id, turn)
        recorded = [e for e in tx.actions(case_id, turn) if e["name"] == "report"]
        if not finished and recorded and recorded[0]["outcome"] == "ACCEPTED":
            refs.append(recorded[0]["message_id"])
            raise RuntimeError("offline checkpoint fault")
        return old(tx, case_id, turn)

    monkeypatch.setattr(DomainTransaction, "end_turn", stop_after_send)

    def respond(ctx):
        if ctx["capability"] == HVA:
            return [
                (
                    "report",
                    {
                        "request_id": ctx["inbound"][0],
                        "content": "No independent factual conclusion.",
                    },
                ),
                WAIT,
            ]
        assert ctx["capability"] == GDA
        if not ctx["workbench"]["feedback"]:
            return [("request", {"receiver": HVA, "content": "Review the note."}), WAIT]
        return [WAIT]

    with pytest.raises(RuntimeError, match="offline checkpoint fault"):
        await diagnose(store, monkeypatch, respond)
    [ref] = refs
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        message = tx.message(CASE, ref)
        assert message["primitive"] == "REPORT" and message["references"] == []
        [closed] = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "closed"]
        assert closed["message_id"] == ref and closed["request_id"] == message["request_id"]
        assert closed["outcome"] == "REPORTED" and not tx.relations(CASE)
