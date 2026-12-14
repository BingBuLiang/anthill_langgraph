"""The actual native structural menu rejects invalid envelopes without inventing writes."""


import pytest

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_runtime_evaluation import WAIT
from test_structural_assertions_k4 import (
    graph, interface, record_nodes, records, structural_case,
)


@pytest.mark.parametrize("defect", ["lost_schema", "unrecognized_tool", "invented_ref", "old_payload"])
async def test_invalid_native_input_does_not_leak_private_arguments(tmp_path, monkeypatch, defect):
    store = SQLiteDomainStore(tmp_path / "feedback.db")
    turns = 0

    def respond(context):
        nonlocal turns
        turns += 1
        if turns == 1:
            proposals = {
                "lost_schema": ("record_topology", "not-an-object"),
                "unrecognized_tool": ("structure_update", {"assertions": [interface(sources=["span:secret"])]}),
                "invented_ref": record_nodes(["span:secret"], interface()),
                "old_payload": ("record_topology", {"world": {"private_key": "span:secret"}}),
            }
            return [proposals[defect], WAIT]
        assert "span:secret" not in str(context["workbench"]["feedback"])
        return [WAIT]

    _, wires = await structural_case(store, monkeypatch, respond)
    assert len(wires) >= 2
    assert not graph(store).nodes
    record, = records(store, "structure_update" if defect == "unrecognized_tool" else "record_topology")
    if defect == "invented_ref":
        assert record["result"]["status"] == "FAILED"
        [error] = record["result"]["errors"]
        assert (error["path"], error["code"]) == ("sources[0]", "SOURCE_UNAVAILABLE")
    else:
        assert record["outcome"] == "REJECTED"
    assert "span:secret" not in str(record)
