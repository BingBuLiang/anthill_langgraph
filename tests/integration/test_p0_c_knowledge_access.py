"""Actual native validation rejects one call without dropping its lawful sibling."""

from test_runtime_evaluation import CASE, WAIT, diagnose

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

PRIVATE = "synthetic-unknown-evidence-input"


async def test_native_batch_keeps_candidate_when_sibling_ref_is_invalid(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "actions.db")
    turns = []

    def respond(ctx):
        turns.append(ctx)
        if len(turns) == 1:
            return [
                ("inspect_evidence", {"ref": PRIVATE}),
                ("propose_hypotheses", {"hypotheses": [{
                    "mechanism": "There may be a local impediment.",
                    "rationale": "This candidate has not been verified.",
                    "fault_targets": ["EXAMPLE"],
                }]}),
            ]
        if len(turns) == 2:
            [rejected, accepted] = ctx["workbench"]["feedback"]
            assert rejected["outcome"] == "REJECTED" and "result" not in rejected
            assert accepted["outcome"] == "EXECUTED"
            assert rejected["turn"] == accepted["turn"]
            assert rejected["ordinal"] == 0 and accepted["ordinal"] == 1
        assert PRIVATE not in str(ctx)
        return [WAIT]

    _, wires = await diagnose(store, monkeypatch, respond)
    assert len(wires) >= 2
    with store.transaction(write=False) as tx:
        [commit] = [event["payload"] for event in tx.diagnosis_events(CASE)
                    if event["kind"] == "cognition_committed"]
        [candidate] = commit["hypotheses"]
        assert candidate["ref"].startswith("hyp:")
        assert not commit["claims"]
