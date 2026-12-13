"""Handoff does not grant the receiver the sender's private raw evidence receipt."""

from collections import Counter

import pytest
from test_runtime_evaluation import CASE, GDA, WAIT, diagnose
from test_structural_assertions_k4 import (
    SCOPING,
    StructuralEnvironment,
    archive_raw,
    records,
    restore,
)

from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.frr import READ_LLDP_NEIGHBORS


@pytest.mark.parametrize("restore_again", [False, True])
async def test_general_must_receive_its_own_archive_window_for_citation(
    tmp_path, monkeypatch, restore_again,
):
    store = SQLiteDomainStore(tmp_path / "case.db")
    n = Counter()
    saved = {}
    text = "EXAMPLE local review reports that the entry is missing.\n"

    def respond(ctx):
        role = ctx["capability"]
        n[role] += 1
        turn = n[role]
        if role == SCOPING:
            if turn == 1:
                saved["source"] = archive_raw(store, sample="peer-record", text=text)
                return [restore(saved["source"])]
            saved["pin"] = ctx["workbench"]["feedback"][0]["result"]["material_ref"]
            return [("handoff", {
                "receiver": GDA, "content": "Remote side remains unresolved.",
                "references": [saved["pin"]],
            }), WAIT]
        if turn == 1:
            assert ctx["events"][0]["message"]["references"] == [saved["pin"]]
            assert saved["pin"] not in ctx["workbench"]["material_refs"]
            assert text not in str(ctx)
            if restore_again:
                return [restore(saved["source"])]
        if turn == 1 + restore_again:
            return [("propose_hypotheses", {"hypotheses": [{
                "ref": "local:mechanism", "mechanism": "Missing local entry limits processing.",
                "rationale": "The independently restored capture reports the missing entry.",
                "fault_targets": ["EXAMPLE"], "basis_refs": [saved["pin"]],
            }]})]
        return [WAIT]

    policy = HostPolicy(
        readable_devices=frozenset({"EXAMPLE"}),
        allowed_operations=frozenset({READ_LLDP_NEIGHBORS}),
    )
    await diagnose(
        store, monkeypatch, respond, root=SCOPING,
        environment=StructuralEnvironment(), allow_model_raw_output=True, host_policy=policy,
    )
    [proposal] = records(store, "propose_hypotheses")
    assert proposal["outcome"] == ("EXECUTED" if restore_again else "REJECTED")
    receipts = records(store, "restore_evidence")
    assert len(receipts) == 1 + restore_again
    assert len({receipt["actor"] for receipt in receipts}) == len(receipts)
    with store.transaction(write=False) as tx:
        deliveries = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "material_delivered"
                      and saved["pin"] in e["refs"]]
        assert len({row["actor"] for row in deliveries}) == 1 + restore_again
