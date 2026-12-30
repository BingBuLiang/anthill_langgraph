"""Control the replay transport with events rather than timing thresholds."""

import asyncio

import pytest
from test_ca_a_structural_discovery import RecordedInventory, query, read, run_captures
from test_host_topology import CAPTURES, LLDP, ROUTE
from test_runtime_evaluation import CASE, GDA, WAIT
from test_scoping_handoff import SCOPE

from anthill.host.budget import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.read_coordinator import ReadCoordinator

CONFIG = "display current-configuration"


@pytest.mark.parametrize("command", [CONFIG, ROUTE])
async def test_agent_joins_inflight_or_promotes_queue(tmp_path, monkeypatch, command):
    store = SQLiteDomainStore(tmp_path / "share.db")
    release, started = asyncio.Event(), asyncio.Event()
    original = RecordedInventory.request
    active = set()
    order = []

    async def delayed(self, path, payload=None):
        if not path.endswith("/execute"):
            return await original(self, path, payload)
        assert payload is not None
        device, cmd = payload["device_name"], payload["command"]
        assert device not in active
        active.add(device)
        order.append((device, cmd))
        try:
            if cmd == CONFIG:
                started.set()
                await release.wait()
            if device == "OTHER":
                assert started.is_set() and "EXAMPLE" in active
            return await original(self, path, payload)
        finally:
            active.remove(device)

    monkeypatch.setattr(RecordedInventory, "request", delayed)
    captures = {"EXAMPLE": CAPTURES["EXAMPLE"], "OTHER": {LLDP: "GE1/0/2 120 GE1/0/1 Example\n"}}
    steps = iter([[read(LLDP), read(LLDP, "OTHER")], [read(command)], [query(layer="functional")]])

    find_shared = ReadCoordinator.shared

    def observed_join(self, request, epochs):
        join = find_shared(self, request, epochs)
        if request.command == command:
            assert join is not None and started.is_set() and not release.is_set()
            asyncio.get_running_loop().call_soon(release.set)
        return join

    monkeypatch.setattr(ReadCoordinator, "shared", observed_join)

    def respond(ctx):
        return next(steps, [WAIT])

    async with asyncio.timeout(5):
        _, _, reads = await run_captures(store, monkeypatch, respond, captures, root=SCOPE)
    assert order[:3] == [("EXAMPLE", LLDP), ("EXAMPLE", CONFIG), ("OTHER", LLDP)]
    assert len(reads) == len(set(reads)) == 4
    assert not active
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(CASE)
        actions: list[dict] = [e for e in journal if e["kind"] == "action"]
        shared = actions[2]
        assert shared["runtime_facts"]["reused"]
        assert shared["runtime_facts"]["adapter_calls"] == 0
        assert shared["feedback"]["text"] == captures["EXAMPLE"][command]
        oid = shared["feedback"]["observation_id"]
        acquisition = tx.acquisition(CASE, oid)
        assert acquisition and acquisition.initiator == "host"
        assert len(tx.observations(CASE)) == 4
        assert tx.budget(CASE)[1].used[BudgetResource.NETWORK_READ] == 4
        assert not tx.budget(CASE)[1].reservations


async def test_handoff_does_not_wait_and_terminal_cancels(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "stop.db")
    original = RecordedInventory.request
    started, stopped = asyncio.Event(), asyncio.Event()

    async def delayed(self, path, payload=None):
        if payload and payload.get("command") == CONFIG:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        return await original(self, path, payload)

    monkeypatch.setattr(RecordedInventory, "request", delayed)
    record = (
        "record_topology",
        dict(
            sources=["task:question"],
            basis="unresolved",
            note="Check access",
            nodes=[dict(id="EXAMPLE", type="device")],
        ),
    )
    steps = iter([[read(LLDP), record], [("handoff", dict(receiver=GDA, references=["EXAMPLE"]))]])

    def respond(ctx):
        if ctx["capability"] == GDA:
            assert started.is_set() and not stopped.is_set()
        return next(steps, [WAIT])

    async with asyncio.timeout(5):
        _, wires, _ = await run_captures(store, monkeypatch, respond, CAPTURES, root=SCOPE)
    assert wires[2]["capability"] == GDA
    assert wires[2]["projection"]["logical_topology"]["captures"] == 1
    assert stopped.is_set()
    with store.transaction(write=False) as tx:
        assert len(tx.observations(CASE)) == 1
        assert tx.budget(CASE)[1].used[BudgetResource.NETWORK_READ] == 2
        assert not tx.budget(CASE)[1].reservations
        assert sum(e["kind"] == "topology_read_unconfirmed" for e in tx.diagnosis_events(CASE)) == 1


async def test_resume_skips_unconfirmed_intent(tmp_path, monkeypatch):
    from anthill.host.topology_collection import TopologyCollector

    store = SQLiteDomainStore(tmp_path / "resume.db")
    original = RecordedInventory.request
    queue = TopologyCollector.__call__
    commands = []
    collectors = []

    async def interrupted(self, path, payload=None):
        if payload and payload.get("command"):
            commands.append(payload["command"])
            if payload["command"] == CONFIG:
                await asyncio.Event().wait()
        return await original(self, path, payload)

    async def crash(self, case_id, event):
        await queue(self, case_id, event)
        collectors.append(self)
        raise RuntimeError("simulated interruption")

    monkeypatch.setattr(RecordedInventory, "request", interrupted)
    monkeypatch.setattr(TopologyCollector, "__call__", crash)
    with pytest.raises(RuntimeError, match="simulated interruption"):
        await run_captures(store, monkeypatch, lambda _: [read(LLDP)], CAPTURES, root=SCOPE)
    assert commands == [LLDP, CONFIG]
    old = collectors[0]
    resumed = TopologyCollector(store, old.read_gateway, old.read_seconds)
    resumed.resume(CASE)
    await asyncio.sleep(0)
    await resumed.reads.close()
    assert commands == [LLDP, CONFIG, ROUTE]
    with store.transaction(write=False) as tx:
        assert [o.command for o in tx.observations(CASE)] == [LLDP, ROUTE]
        assert tx.budget(CASE)[1].used[BudgetResource.NETWORK_READ] == 3
