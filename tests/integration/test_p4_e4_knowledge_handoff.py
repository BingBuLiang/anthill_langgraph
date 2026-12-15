"""Only committed and locally evidenced structure can survive a native handoff."""


from test_runtime_evaluation import CASE, GDA, WAIT, diagnose
from test_structural_assertions_k4 import (
    SCOPING,
)

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


async def test_free_text_remains_unresolved_without_committing_topology(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "no-observations.db")
    note = "The physical attachment remains unknown."

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            if "handoff" not in ctx:
                return [("inform", {"receiver": GDA, "note": note}), WAIT]
            return [("handoff", {"receiver": GDA, "references": []}), WAIT]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, root=SCOPING)
    with store.transaction(write=False) as tx:
        assert not tx.topology(CASE).edges and not tx.spans(CASE)
        assert not tx.observations(CASE)
        [notice, transfer] = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "sent"]
        saved = tx.message(CASE, transfer["message_id"])
        assert tx.message(CASE, notice["message_id"])["note"] == note
        assert saved["primitive"] == "HANDOFF" and not saved["references"]
