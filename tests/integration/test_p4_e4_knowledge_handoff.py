"""Only committed and locally evidenced structure can survive a native handoff."""

from collections import Counter
from types import SimpleNamespace

import pytest
from test_runtime_evaluation import CASE, GDA, WAIT, diagnose
from test_structural_assertions_k4 import (
    SCOPING,
    StructuralEnvironment,
    archive_raw,
    graph,
    interface,
    record_nodes,
    records,
    restore,
)

from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.frr import READ_LLDP_NEIGHBORS


@pytest.mark.parametrize("forged_handoff", [False, True])
async def test_local_structure_does_not_accept_remote_basis_or_uncommitted_refs(
    tmp_path, monkeypatch, forged_handoff,
):
    store = SQLiteDomainStore(tmp_path / "structure.db")
    env = StructuralEnvironment()
    env.topology = SimpleNamespace(
        lab_name="records", devices=frozenset({"EXAMPLE", "OTHER"}),
        device_capabilities={},
    )
    turns = Counter()
    refs = {}
    message = "The local property is recorded; the remote attachment remains unresolved."

    def respond(ctx):
        capability = ctx["capability"]
        turns[capability] += 1
        n = turns[capability]
        pack = ctx["workbench"]
        if capability == GDA:
            if n == 1:
                assert ctx["events"][0]["message"]["content"] == message
                assert not pack["feedback"]
                assert ctx["events"][0]["message"]["references"] == [refs["local"]]
                assert refs["local"] not in pack["material_refs"]
                assert "other-private-token" not in str(pack)
            return [WAIT]
        if n == 1:
            local = archive_raw(store, sample="local", text="EXAMPLE interface eth0 is UP.\n"
                                "EXAMPLE eth0 circuit label copper.\n")
            other = archive_raw(store, sample="other", text="OTHER interface eth0 is UP.\n"
                                "OTHER eth0 circuit label other-private-token.\n", device="OTHER")
            return [restore(local), restore(other)]
        if n == 2:
            first, second = (e["result"]["material_ref"] for e in pack["feedback"])
            refs["local"] = first
            return [
                record_nodes([first], interface(properties={"circuit_label": "copper"})),
                record_nodes(["span:undelivered"], interface(properties={"remote_marker": "other-private-token"})),
            ]
        cited = ["topology:uncommitted@1"] if n == 3 and forged_handoff else [refs["local"]]
        return [("handoff", {"receiver": GDA, "content": message, "references": cited}), WAIT]

    policy = HostPolicy(
        readable_devices=frozenset({"EXAMPLE", "OTHER"}),
        allowed_operations=frozenset({READ_LLDP_NEIGHBORS}),
    )
    await diagnose(
        store, monkeypatch, respond, root=SCOPING, environment=env,
        allow_model_raw_output=True, host_policy=policy,
    )
    local, remote = records(store, "record_topology")
    assert local["result"]["status"] == "UPDATED"
    assert remote["result"]["status"] == "FAILED"
    assert remote["result"]["errors"][0]["code"] == "SOURCE_UNAVAILABLE"
    [node] = graph(store).nodes.values()
    assert node.properties["circuit_label"][0].value == "copper"
    assert node.properties["circuit_label"][0].sources == [refs["local"]]
    assert "remote_marker" not in node.properties
    transfers = records(store, "handoff")
    assert [e["outcome"] for e in transfers] == (
        ["REJECTED", "ACCEPTED"] if forged_handoff else ["ACCEPTED"]
    )


async def test_free_text_remains_unresolved_without_committing_topology(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "no-observations.db")
    note = "The physical attachment remains unknown."

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            return [("handoff", {"receiver": GDA, "content": note}), WAIT]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, root=SCOPING)
    with store.transaction(write=False) as tx:
        assert not tx.topology(CASE).edges and not tx.evidence(CASE)
        assert not tx.observations(CASE)
        [transfer] = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "sent"]
        saved = tx.message(CASE, transfer["message_id"])
        assert saved["content"] == note and not saved["references"]
