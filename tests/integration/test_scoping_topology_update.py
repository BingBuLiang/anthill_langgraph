"""Topology assertion guards checked at the real SDK response and SQLite commit."""

import pytest

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_runtime_evaluation import WAIT
from test_structural_assertions_k4 import (
    graph, records, structural_case,
)


@pytest.mark.parametrize("invalid", [
    {"world": {"new_nodes": []}},
    {"operations": [{"id": "EXAMPLE", "type": "device", "basis": "observed", "sources": ["span:none"]}]},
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
        return [("record_topology", invalid), WAIT]

    await structural_case(store, monkeypatch, respond)
    [record] = records(store, "record_topology")
    assert record["outcome"] == "REJECTED"
    assert not graph(store).nodes and not graph(store).edges
