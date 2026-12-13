"""Hard Scoping raw-text allowance never truncates the authoritative capture archive."""

from collections import Counter

from test_runtime_evaluation import CASE, GDA, WAIT, diagnose
from test_structural_assertions_k4 import (
    SCOPING,
    StructuralEnvironment,
    archive_raw,
    records,
    restore,
)

from anthill.host.resources import BudgetResource as Budget
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.frr import READ_LLDP_NEIGHBORS

CEILING = 24 * 1024
SMALL = "local transcript: fixture. " * 78
LARGE = "large archived entry: fixture. " * 2048


async def test_raw_budget_preserves_large_archive_and_limits_delivery(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "case.db")
    turns = Counter()
    refs = []

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        turn = turns[role]
        if role == GDA:
            assert "large archived entry" not in str(ctx)
            assert "local transcript" not in str(ctx)
            return [WAIT]
        if turn == 1:
            for index in range(12):
                text = (str(index) + " " + SMALL)[:2048]
                assert len(text.encode()) == 2048
                refs.append(archive_raw(store, sample=f"small-{index}", text=text))
            refs.append(archive_raw(store, sample="large", text=LARGE))
            return [restore(ref) for ref in refs[:12]]
        if turn == 2:
            feedback = ctx["workbench"]["feedback"]
            assert len(feedback) == 12 and all(e["result"]["end_byte"] == 2048 for e in feedback)
            return [restore(refs[-1])]
        [denied] = ctx["workbench"]["feedback"]
        assert denied["reason_code"] == "BUDGET_EXHAUSTED"
        return [("handoff", {"receiver": GDA, "content": "Case has exhausted raw budget."}), WAIT]

    policy = HostPolicy(
        readable_devices=frozenset({"EXAMPLE"}),
        allowed_operations=frozenset({READ_LLDP_NEIGHBORS}),
    )
    await diagnose(
        store, monkeypatch, respond, root=SCOPING, environment=StructuralEnvironment(),
        allow_model_raw_output=True, host_policy=policy,
        quotas={Budget.MODEL_RAW_BYTES: CEILING},
    )
    assert turns[SCOPING] == 3
    assert [e["outcome"] for e in records(store, "restore_evidence")] == (
        ["EXECUTED"] * 12 + ["REJECTED"]
    )
    with store.transaction(write=False) as tx:
        ledger = tx.budget(CASE)[1]
        assert ledger.used[Budget.MODEL_RAW_BYTES] == CEILING
        assert ledger.used[Budget.ARCHIVE_SCAN_BYTES] == CEILING
        assert ledger.used[Budget.EVIDENCE_ACCESS] == 12 and not ledger.reservations
        pick = tx.observation(CASE, refs[-1]).raw_output_refs[0]
        assert pick.captured_bytes == len(LARGE.encode()) and pick.capture_complete
        assert all(span.observation_id != refs[-1] for span in tx.spans(CASE))
    inspected = []
    archive = store.raw_outputs(CASE).read_capture(
        pick.digest, pick.captured_bytes, account=inspected.append,
    )
    assert archive == LARGE.encode() and sum(inspected) == len(archive)
