"""The actual native structural menu rejects invalid envelopes without inventing writes."""

import pytest

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_runtime_evaluation import WAIT
from test_structural_assertions_k4 import archive_raw, assert_items, graph, item, records, restore, structural_case


@pytest.mark.parametrize("count", [0, 5, 7])
async def test_actual_native_validation_feedback_and_parser_reuse(tmp_path, monkeypatch, count):
    store = SQLiteDomainStore(tmp_path / "feedback.db")
    turns = 0

    def respond(context):
        nonlocal turns
        turns += 1
        if turns == 1:
            return [restore(archive_raw(store))]
        if turns == 2:
            p = context["workbench"]["feedback"][0]["result"]["material_ref"]
            return [assert_items(*([item(p)] * count)), assert_items(item(p))]
        return [WAIT]

    await structural_case(store, monkeypatch, respond)
    rejected, accepted = records(store, "assert_structure")
    assert rejected["outcome"] == "REJECTED" and rejected["reason_code"] == "INVALID_ACTION"
    assert rejected.get("result") is None
    assert accepted["ordinal"] == 1
    assert accepted["result"]["assertions"][0]["outcome"] == "WRITTEN"
    assert len(graph(store).nodes) == 1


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
        assert record["result"]["assertions"][0]["outcome"] == "SOURCE_NOT_AUTHORIZED"
    else:
        assert record["outcome"] == "REJECTED"
    assert "span:secret" not in str(record)
