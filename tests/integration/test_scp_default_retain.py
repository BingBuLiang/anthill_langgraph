"""Scoping can restore folded bytes only while their source remains current."""

import json

from test_p2_material_visibility import MARKER, READ, READ_POLICY, Replay
from test_runtime_evaluation import CASE, GDA, WAIT, diagnose

from anthill.host.budget import BudgetResource
from anthill.host.history import SCOPING
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


async def test_scp_keeps_authorized_capture_without_recharging_and_drops_revocation(
    tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "scp.db")
    replay = Replay()
    wires = []

    def respond(ctx):
        stage = len(wires)
        if stage == 1:
            return [READ]
        wire = json.dumps(wires[-1])
        if stage == 2:
            assert wire.count(MARKER) == 1
            return [("query_topology", {"purpose": "Check links."})]
        if stage == 3:
            assert wire.count(MARKER) == 1
            assert "window:O1:0:38" in ctx["projection"]["material_refs"]
            return [("read_observation", {"purpose": "Verify output.", "observation": "O1"})]
        if stage == 4:
            assert wire.count(MARKER) == 1
            assert ctx["projection"]["feedback"][0]["result"]["text"] == MARKER + "\n"
            assert "window:O1:0:38" in ctx["projection"]["material_refs"]
            with store.transaction() as tx:
                tx.record(CASE, kind="runtime_epochs", config_epoch="new", state_epoch="new")
            return [("read_observation", {"purpose": "Verify output.", "observation": "O1"})]
        assert MARKER not in wire
        assert "window:O1:0:38" not in ctx["projection"]["material_refs"]
        assert not ctx["projection"]["evidence_index"]
        if stage == 5:
            assert ctx["projection"]["feedback"][0]["reason_code"] == "ARCHIVE_SOURCE_STALE"
        if "handoff" in ctx:
            return [("handoff", {"receiver": GDA, "references": []})]
        return [WAIT]

    await diagnose(
        store, monkeypatch, respond, environment=replay.environment(), host_policy=READ_POLICY,
        allow_model_raw_output=True, submitted=wires, root=SCOPING,
    )
    assert len(wires) >= 5 and replay.reads == 1
    with store.transaction(write=False) as tx:
        ledger = tx.budget(CASE)[1]
        assert ledger.used[BudgetResource.MODEL_RAW_BYTES] == len((MARKER + "\n").encode())
        assert ledger.used[BudgetResource.NETWORK_READ] == 1
