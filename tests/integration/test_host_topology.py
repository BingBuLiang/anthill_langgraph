"""Exercise actual SDK calls, gateway, archive and handoff without a model service."""

import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_runtime_evaluation import CASE, GDA, WAIT
from test_scoping_handoff import SCOPE

from anthill.context.history import _feedback_current
from anthill.host.budget import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

LLDP = "display lldp neighbor brief"
ROUTE = "display ip routing-table"
CAPTURES = {
    "EXAMPLE": {
        LLDP: "GE1/0/1 120 GE1/0/2 Other\n",
        ROUTE: "192.0.2.0/24 Direct 0 0 D 192.0.2.1 GE1/0/1\n",
        "display current-configuration": (
            "interface GE1/0/1\n ip address 192.0.2.1 255.255.255.0\n#\n"
        ),
    },
    "OTHER": {LLDP: "GE1/0/2 120 GE1/0/1 Example\n", ROUTE: "other\n"},
}


async def test_shared_topology(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "test.db")
    record = (
        "record_topology",
        dict(
            sources=["task:question"],
            basis="unresolved",
            note="Check link",
            nodes=[dict(id="EXAMPLE", type="device")],
        ),
    )
    handoff = ("handoff", dict(receiver=GDA, references=["EXAMPLE"]))
    steps = iter(
        [
            [read(LLDP), record],
            [handoff],
            [query(layer="functional"), read(ROUTE)],
            [
                (
                    "query_topology",
                    dict(layer="l3", src_ip="192.0.2.1", dst_ip="192.0.2.2", purpose="route"),
                )
            ],
        ]
    )
    submitted = []
    _, wires, reads = await run_captures(
        store,
        monkeypatch,
        lambda ctx: next(steps, [WAIT]),
        CAPTURES,
        root=SCOPE,
        submitted=submitted,
    )
    with store.transaction(write=False) as tx:
        actions: list[dict] = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "action"]
        assert len(reads) == len(set(reads)) == 3
        assert all(device == "EXAMPLE" for device, _ in reads)
        assert tx.budget(CASE)[1].used[BudgetResource.NETWORK_READ] == 3
        assert list(tx.topology(CASE).nodes) == ["EXAMPLE"]
        assert wires[2]["capability"] == GDA
        assert wires[2]["projection"]["logical_topology"]["captures"] == 3
        assert actions[3]["feedback"]["derived"]["rows"][0]["relation"] == "has_interface"
        assert actions[4]["runtime_facts"]["reused"]
        assert actions[4]["feedback"]["text"] == CAPTURES["EXAMPLE"][ROUTE]
        assert actions[5]["feedback"]["derived"]["rows"][0]["status"] == "connected"
        assert "has_interface" in str(submitted[3]["messages"])
        # Old path receipts retain their snapshot and actor checks after the menu change.
        legacy = dict(actions[5], name="trace_path")
        assert _feedback_current(legacy, None, tx, CASE, {}, legacy["actor"], True)
        assert not _feedback_current(legacy, None, tx, CASE, {}, "another-actor", True)


@pytest.mark.parametrize("mode", ["disabled", "passive", "adaptive"])
async def test_scope_and_modes(tmp_path, monkeypatch, mode):
    store = SQLiteDomainStore(tmp_path / "mode.db")
    steps = iter(
        [
            [read(LLDP)],
            [query(layer="functional"), query(layer="l3", src_ip="192.0.2.1", dst_ip="192.0.2.2")],
            [read(LLDP)],
        ]
    )
    _, _, reads = await run_captures(
        store,
        monkeypatch,
        lambda _: next(steps, [WAIT]),
        CAPTURES,
        root=SCOPE,
        readable={"EXAMPLE"},
        topology_mode=mode,
        max_concurrent_model_calls=2,
    )
    assert len(reads) == len(set(reads)) == (3 if mode == "adaptive" else 1)
    with store.transaction(write=False) as tx:
        actions: list[dict] = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "action"]
        result = actions[1]["feedback"]
        path = actions[2]["feedback"]
        if mode == "disabled":
            assert result["status"] == path["status"] == "FAILED"
            assert "derived" not in path
        else:
            assert result["derived"]["captures"] == path["derived"]["captures"] == len(reads)
            assert bool(result["derived"]["rows"]) == (mode == "adaptive")


@pytest.mark.parametrize("limit", [1, 3])
async def test_incomplete_collection(tmp_path, monkeypatch, limit):
    store = SQLiteDomainStore(tmp_path / "limited.db")
    captures = {
        "EXAMPLE": {**CAPTURES["EXAMPLE"], ROUTE: "Error: Wrong parameter found at '^' position."}
    }
    steps = iter([[read(LLDP)], [query(layer="l3", address="192.0.2.2")]])
    _, _, reads = await run_captures(
        store,
        monkeypatch,
        lambda _: next(steps, [WAIT]),
        captures,
        root=SCOPE,
        quotas={BudgetResource.NETWORK_READ: limit},
    )
    assert len(reads) == limit
    with store.transaction(write=False) as tx:
        actions: list[dict] = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "action"]
        assert actions[0]["feedback"]["command_status"] == "SUCCEEDED"
        page = actions[1]["feedback"]["derived"]
        assert page["excluded"] == int(limit == 3)
        assert page["rows"] == []
        assert tx.budget(CASE)[1].used[BudgetResource.NETWORK_READ] == limit


async def test_epoch_invalidates_derived_snapshot(tmp_path, monkeypatch):
    from anthill.host.topology_view import TopologyView

    store = SQLiteDomainStore(tmp_path / "epochs.db")
    steps = iter([[read(LLDP)]])
    await run_captures(store, monkeypatch, lambda _: next(steps, [WAIT]), CAPTURES, root=SCOPE)
    view = TopologyView()
    with store.transaction() as tx:
        old = view.select(tx, CASE)
        assert len(old.outputs) == 3
        tx.record(CASE, kind="runtime_epochs", config_epoch="new", state_epoch="new")
        assert not view.select(tx, CASE).outputs


async def test_no_collection_without_text_access(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "restricted.db")
    steps = iter([[read(LLDP)], [query(layer="functional")]])
    _, _, reads = await run_captures(
        store,
        monkeypatch,
        lambda _: next(steps, [WAIT]),
        CAPTURES,
        root=SCOPE,
        allow_model_raw_output=False,
    )
    assert reads == [("EXAMPLE", LLDP)]
    with store.transaction(write=False) as tx:
        actions: list[dict] = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "action"]
        assert actions[1]["feedback"]["status"] == "FAILED"
        assert "derived" not in actions[1]["feedback"]
