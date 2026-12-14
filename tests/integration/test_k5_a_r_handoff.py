"""Complete topology bundles and actual generic handoff of structural knowledge."""

from collections import Counter

import pytest
from test_p2_material_visibility import READ_POLICY
from test_runtime_evaluation import GDA, HVA, WAIT
from test_structural_assertions_k4 import (
    SCOPING,
    archive_raw,
    graph,
    interface,
    record_nodes,
    restore,
    structural_case,
)

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
@pytest.mark.parametrize("recipient", [GDA, HVA])
async def test_committed_topology_survives_handoff_without_private_receipts(
    tmp_path, monkeypatch, recipient,
):
    store = SQLiteDomainStore(tmp_path / "handoff-structure.db")
    calls = Counter()
    refs = {}

    def respond(ctx):
        cap = ctx["capability"]
        calls[cap] += 1
        step = calls[cap]
        if cap == SCOPING and step == 1:
            observation = archive_raw(
                store, command="display interface brief", platform="ctbench-display",
            )
            return [restore(observation)]
        if cap == SCOPING and step == 2:
            [read] = ctx["workbench"]["feedback"]
            refs["raw"] = read["result"]["material_ref"]
            return [record_nodes([refs["raw"]], interface())]
        if cap == SCOPING and step == 3:
            [node] = graph(store).nodes.values()
            refs["node"] = node.id
            [visible] = ctx["workbench"]["topology"]["nodes"]
            assert visible["id"] == node.id
            [refs["pin"]] = [p for p in ctx["workbench"]["material_refs"] if p.startswith("topology:node:")]
            return [("handoff", {"receiver": recipient, "content": "Continue structural review.",
                                 "references": [refs["pin"]]}), WAIT]
        assert cap == recipient
        if step == 1:
            [notice] = [e["message"] for e in ctx["events"]]
            assert notice["primitive"] == "HANDOFF" and notice["receiver"] == ctx["instance_handle"]
            assert notice["references"] == [refs["pin"]]
            assert not ctx["workbench"]["feedback"]
            assert refs["raw"] not in ctx["workbench"]["material_refs"]
            assert any(row["id"] == refs["node"] for row in ctx["workbench"]["topology"]["nodes"])
        return [WAIT]

    await structural_case(store, monkeypatch, respond, host_policy=READ_POLICY)
    assert calls[SCOPING] == 3 and calls[recipient] >= 1
