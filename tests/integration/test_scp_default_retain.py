"""SCP retains authorized historical bytes across turns, never across revocation."""

from datetime import UTC, datetime

from test_p2_material_visibility import MARKER, READ, READ_POLICY, Replay
from test_runtime_evaluation import CASE, WAIT, diagnose

from anthill.contracts.enums import BudgetResource
from anthill.evidence.ledger import EvidenceInvalidation, InvalidationKind
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import CapabilityRegistry


async def test_scp_keeps_authorized_capture_without_recharging_and_drops_revocation(
    tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "scp.db")
    replay = Replay()
    turns = []
    saved = []

    def respond(ctx):
        turns.append(ctx["instance_handle"])
        stage = len(turns)
        working = ctx["workbench"].get("evidence_working_set", ())
        if stage == 1:
            return [READ]
        if stage == 2:
            with store.transaction(write=False) as tx:
                [row] = tx.observations(CASE)
                saved.append(row)
            return [("restore_evidence", {"observation_ids": [saved[0].observation_id]})]
        if stage == 3:
            assert MARKER in str(ctx)
            return [("query_topology", {"mode": "LIST_DEVICES"})]
        if stage == 4:
            assert MARKER in str(working)
            with store.transaction() as tx:
                tx.append_invalidation(CASE, EvidenceInvalidation(
                    evidence_id=f"ev:{saved[0].observation_id}:raw-cli",
                    kind=InvalidationKind.RELIABILITY,
                    reason="The underlying capture is now withdrawn.",
                    recorded_at=datetime.now(UTC),
                ))
            return [("query_topology", {"mode": "LIST_DEVICES"})]
        assert MARKER not in str(ctx)
        assert not any(ref.startswith("span:") for ref in ctx["workbench"]["material_refs"])
        return [WAIT]

    await diagnose(
        store, monkeypatch, respond, environment=replay.environment(), host_policy=READ_POLICY,
        capabilities=CapabilityRegistry(()), allow_model_raw_output=True,
    )
    assert len(turns) >= 5 and replay.reads == 1
    with store.transaction(write=False) as tx:
        ledger = tx.budget(CASE, "execution")[1]
        assert ledger.used[BudgetResource.MODEL_RAW_BYTES] == len((MARKER + "\n").encode())
        assert ledger.used[BudgetResource.NETWORK_READ] == 1
