"""Topology assertion guards checked at the real SDK response and SQLite commit."""

import pytest

from anthill.network.object_ref import ObjectRef
from anthill.topology.relations import RelationOrigin, TopologySource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_runtime_evaluation import CASE, WAIT
from test_structural_assertions_k4 import archive_raw, assert_items, graph, item, records, restore, structural_case


@pytest.mark.parametrize("changed", ["topology", "scope", "evidence"])
async def test_structural_commit_never_applies_actions_bound_to_changed_context(
    tmp_path, monkeypatch, changed,
):
    store = SQLiteDomainStore(tmp_path / "stale-context.db")
    attempted = 0
    before = None
    captured = None

    def respond(context):
        nonlocal attempted, before, captured
        attempted += 1
        if attempted == 1:
            captured = archive_raw(store)
            return [restore(captured)]
        if attempted == 2:
            raw = context["workbench"]["feedback"][0]["result"]["material_ref"]
            with store.transaction() as tx:
                before = tx.topology(CASE)
                if changed == "topology":
                    revised = before.model_copy(deep=True)
                    revised.put_node(
                        ObjectRef(object_type="INTERFACE", identity={"device": "EXAMPLE", "name": "other"}),
                        TopologySource(origin=RelationOrigin.USER_REPORTED, refs=("report:other",)),
                    )
                    tx.replace_topology(before, revised)
                    before = revised
                elif changed == "scope":
                    scope = tx.scope(CASE)
                    tx.replace_scope(scope.model_copy(update={"revision": scope.revision + 1}),
                                     expected_revision=scope.revision)
                else:
                    tx.mark_evidence_invalid(CASE, f"ev:{captured}:raw-cli", "no longer applicable")
            return [assert_items(item(raw), item(raw, "EXAMPLE interface different"))]
        return [WAIT]

    await structural_case(store, monkeypatch, respond)
    [record] = records(store, "assert_structure")
    if changed == "evidence":
        assert [item["outcome"] for item in record["result"]["assertions"]] == ["SOURCE_NOT_AUTHORIZED"] * 2
    else:
        assert record["outcome"] == "REJECTED"
        assert record["reason_code"] == (
            "TOPOLOGY_CONTEXT_CHANGED" if changed == "topology" else "DIAGNOSIS_READ_SCOPE_CHANGED"
        )
    assert graph(store) == before
    with store.transaction(write=False) as tx:
        assert len(tx.observations(CASE)) == 1


@pytest.mark.parametrize("invalid", [
    {"world": {"new_nodes": []}},
    {"assertions": [{"subject": "EXAMPLE", "basis_refs": ["span:unknown"], "need_create": True}]},
    {"assertions": [{"subject": "EXAMPLE", "basis_refs": ["span:unknown", "span:unknown"]}]},
    {"assertions": [{"subject": "EXAMPLE", "basis_refs": ["obs:guess"]}]},
    {"assertions": [{"subject": "EXAMPLE", "basis_refs": ["ev:obs:guess:raw-cli"]}]},
])
async def test_legacy_untyped_or_undelivered_input_cannot_publish_structure(tmp_path, monkeypatch, invalid):
    store = SQLiteDomainStore(tmp_path / "admission.db")
    sent = False

    def respond(context):
        nonlocal sent
        if sent:
            return [WAIT]
        sent = True
        return [("assert_structure", invalid), WAIT]

    await structural_case(store, monkeypatch, respond)
    [record] = records(store, "assert_structure")
    if record["outcome"] == "EXECUTED":
        assert record["result"]["assertions"][0]["outcome"] in {
            "INVALID_ARGUMENTS", "SOURCE_NOT_AUTHORIZED",
        }
    else:
        assert record["outcome"] == "REJECTED" and record["reason_code"] == "INVALID_ACTION"
    assert not graph(store).nodes and not graph(store).edges
