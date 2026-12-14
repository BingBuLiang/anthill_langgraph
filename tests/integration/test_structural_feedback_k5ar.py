"""The actual native structural menu rejects invalid envelopes without inventing writes."""


import pytest

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_runtime_evaluation import WAIT
from test_structural_assertions_k4 import (
    assert_items, graph, item, records, structural_case,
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
                "lost_schema": ("assert_structure", "not-an-object"),
                "unrecognized_tool": ("structure_update", {"assertions": [item("span:secret")]}),
                "invented_ref": assert_items(item("span:secret")),
                "old_payload": ("assert_structure", {"world": {"private_key": "span:secret"}}),
            }
            return [proposals[defect], WAIT]
        assert "span:secret" not in str(context["workbench"]["feedback"])
        return [WAIT]

    _, wires = await structural_case(store, monkeypatch, respond)
    assert len(wires) >= 2
    assert not graph(store).nodes
    record, = records(store, "structure_update" if defect == "unrecognized_tool" else "assert_structure")
    if defect == "invented_ref":
        assert not record["result"]["operations"][0]["ok"]
    else:
        assert record["outcome"] == "REJECTED"
    assert "span:secret" not in str(record)
