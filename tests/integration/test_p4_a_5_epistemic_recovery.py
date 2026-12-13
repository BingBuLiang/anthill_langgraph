"""The new journal and E–C–H graph replay without writing or changing identities."""

from collections import Counter

import pytest
from test_runtime_evaluation import CASE, GDA, WAIT, diagnose

from anthill.contracts.errors import ContractViolation
from anthill.infrastructure.diagnosis_trace import recover_diagnosis_trace
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


async def test_claim_and_exact_event_replay_by_stored_case_identity(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "persist.db")
    turns = Counter()
    claim = []

    def respond(ctx):
        turns[GDA] += 1
        if turns[GDA] == 1:
            return [
                (
                    "submit_claims",
                    {
                        "claims": [
                            {"ref": "local:record", "statement": "A neutral document exists."}
                        ]
                    },
                )
            ]
        if turns[GDA] == 2:
            [action] = ctx["workbench"]["feedback"]
            claim.extend(action["result"]["claims"])
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    persisted = SQLiteDomainStore(store.path, read_only=True)
    snapshot = recover_diagnosis_trace(persisted, CASE)
    assert snapshot["checkpoint_status"] == "COMPLETE"
    with persisted.transaction(write=False) as tx:
        before = tx.diagnosis_events(CASE)
        records = [e["payload"] for e in before if e["kind"] == "cognition_committed"]
        assert len(records) == 1
        [record] = records[0]["claims"]
        assert claim == [f"{record['ref']}@{record['version']}"]
    assert snapshot["events"] == list(before)
    ident = next(i for i, e in enumerate(before, 1) if e["kind"] == "cognition_committed")
    with store.transaction() as tx:
        tx.append_diagnosis_event(CASE, ident, before[ident - 1])
        with pytest.raises(ContractViolation, match="conflicting diagnosis event"):
            tx.append_diagnosis_event(CASE, ident, {"kind": "forged"})
    assert recover_diagnosis_trace(persisted, CASE) == snapshot
