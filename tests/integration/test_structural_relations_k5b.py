"""A bounded attributed association is never equivalent to proven forwarding."""

from types import SimpleNamespace

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_runtime_evaluation import WAIT
from test_structural_assertions_k4 import (
    StructuralEnvironment, archive_raw, assert_items, graph, item, records, restore, structural_case,
)


class DualEndpointEnvironment(StructuralEnvironment):
    topology = SimpleNamespace(
        lab_name="report-fixture", devices=frozenset({"EXAMPLE", "PAPER"}), device_capabilities={},
    )


async def test_association_never_supplies_missing_gateway_or_physical_path(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "association.db")
    phase = 0
    pins = []

    def relation(label, **attrs):
        return {
            "subject": "EXAMPLE interface e1", "target": "PAPER interface e2",
            "relation": label, "basis_refs": pins,
            "reason": "The two reports identify their interfaces and one common sample.",
            **({"attributes": attrs} if attrs else {}),
        }

    def respond(context):
        nonlocal phase
        phase += 1
        if phase == 1:
            return [
                restore(archive_raw(store, "left", "Local interface e1 reports sample 18.\n")),
                restore(archive_raw(
                    store, "right", "Local interface e2 reports sample 18.\n", device="PAPER",
                )),
            ]
        if phase == 2:
            pins.extend(row["result"]["material_ref"] for row in context["workbench"]["feedback"])
            return [assert_items(
                item(pins[0], "EXAMPLE interface e1"),
                item(pins[1], "PAPER interface e2"),
            )]
        if phase == 3:
            return [assert_items(
                relation("default_gateway_via", virtual_ip="192.0.2.20", vrid=3),
                relation("physical_link"),
                relation("observed_sample_corroboration", match_basis="sample 18"),
                relation("different_sample_corroboration", virtual_ip="192.0.2.20"),
            )]
        if phase == 4:
            return [("query_topology", {"mode": "FIND_PATH", "path_query": {
                "kind": "STRUCTURAL", "start": {
                    "object_type": "INTERFACE", "identity": {"device": "EXAMPLE", "name": "e1"},
                },
                "target": {"object_type": "INTERFACE", "identity": {"device": "PAPER", "name": "e2"}},
            }})]
        return [WAIT]

    await structural_case(store, monkeypatch, respond, environment=DualEndpointEnvironment())
    endpoints, attempted = [row["result"]["assertions"] for row in records(store, "assert_structure")]
    assert [row["outcome"] for row in endpoints] == ["WRITTEN", "WRITTEN"]
    assert [row["outcome"] for row in attempted] == [
        "WRITTEN", "UNSUPPORTED_REPRESENTATION", "WRITTEN", "WRITTEN",
    ]
    assert attempted[1]["code"] == "STRUCTURAL_USE_OPEN_RELATION"
    edges = graph(store).edges.values()
    assert {edge.relation_label for edge in edges} == {
        "open:default_gateway_via", "open:observed_sample_corroboration",
        "open:different_sample_corroboration",
    }
    for edge in edges:
        assert edge.relation_type == "OPEN"
        assert set(edge.sources[0].refs) == set(pins)
        assert edge.sources[0].origin == "AGENT_PROPOSED"
        assert edge.sources[0].producer.index == {
            "open:default_gateway_via": 0, "open:observed_sample_corroboration": 2,
            "open:different_sample_corroboration": 3,
        }[edge.relation_label]
    [query] = records(store, "query_topology")
    path = query["result"]["path_result"]
    assert path["completeness"] != "COMPLETE"
    assert not any(candidate.get("reaches_target") for candidate in path.get("paths", ()))
