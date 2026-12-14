"""Evidence-backed structural discovery at the current production Case and SDK boundary."""

import json

import pytest

from anthill.host.resources import BudgetResource
from anthill.case.records import CaseStatus
from anthill.network.reads import READ_CLI
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import CapabilityRegistry

from test_runtime_evaluation import CASE, GDA, WAIT, diagnose

DEVICE = "EXAMPLE"
ADDRESS = """1: lo: <UP>
2: eth0: <UP>
    link/ether 00:11:22:33:44:55
    inet 192.0.2.7/24 scope global eth0
"""
ROUTE = "default via 192.0.2.1 dev eth0\n192.0.2.0/24 dev eth0 scope link\n"


class RecordedInventory:
    """Only local static fixture envelopes, not a live HTTP client."""

    def __init__(self, commands):
        self.commands = commands
        self.reads = []

    async def request(self, path, payload=None):
        if path == "/ip/health":
            body = {"status": "ok"}
        elif path == "/ip/api/agent/get_devices_list":
            body = {"status": "success", "question_id": 2,
                    "devices": sorted(self.commands), "device_count": len(self.commands)}
        elif path == "/ip/api/agent/execute":
            device, command = payload["device_name"], payload["command"]
            self.reads.append((device, command))
            body = {"status": "success", "device_name": device,
                    "command_executed": command, "result": self.commands[device][command]}
        else:
            raise AssertionError(path)
        return HTTPReply(status=200, body=json.dumps(body).encode())


async def run_captures(store, monkeypatch, respond, captures, *, readable=None, platforms=None, **options):
    replay = RecordedInventory(captures)
    environment = CTBenchEnvironment(
        replay, 2, {device: tuple(commands) for device, commands in captures.items()},
        replay_platforms=platforms or {},
    )
    policy = HostPolicy(
        readable_devices=frozenset(captures if readable is None else readable),
        allowed_operations=frozenset({READ_CLI}),
    )
    result, wires = await diagnose(
        store, monkeypatch, respond, environment=environment, host_policy=policy,
        capabilities=CapabilityRegistry(()), **options,
    )
    return result, wires, replay.reads


def query(**args):
    return "query_topology", args


def read(command, device=DEVICE):
    return "read_cli", {"device": device, "command": command, "purpose": "Review an offline fixture record."}


@pytest.mark.parametrize("root", [GDA, "diagnosis.scoping"])
async def test_authorized_capture_alone_does_not_change_address_query(
    root, tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "structure.db")
    n = 0

    def respond(context):
        nonlocal n
        n += 1
        feedback = context["workbench"]["feedback"]
        if n == 1:
            return [query(address="192.0.2.7")]
        if n == 2:
            [empty] = feedback
            assert empty["outcome"] == "EXECUTED" and not empty["result"].get("nodes")
            return [("list_commands", {"device": DEVICE}), read("ip addr", "PRIVATE")]
        if n == 3:
            commands, denied = feedback
            assert "ip addr" in str(commands["result"])
            assert denied["reason_code"] == "POLICY_DENIED"
            return [read("ip addr")]
        if n == 4:
            assert feedback[0]["result"]["status"] == "SUCCEEDED"
            return [query(address="192.0.2.7")]
        if n == 5:
            [lookup] = feedback
            assert lookup["outcome"] == "EXECUTED"
            assert not lookup["result"].get("nodes")
        return [WAIT]

    result, _, reads = await run_captures(
        store, monkeypatch, respond, {DEVICE: {"ip addr": ADDRESS}, "PRIVATE": {"ip addr": ADDRESS}},
        readable={DEVICE}, root=root,
    )
    assert result.status is CaseStatus.STOPPED and reads == [(DEVICE, "ip addr")]
    with store.transaction(write=False) as tx:
        assert tx.budget(CASE)[1].used[BudgetResource.NETWORK_READ] == 1
        [observation] = tx.observations(CASE)
        assert observation.device == DEVICE
        topology = tx.topology(CASE)
        assert not topology.nodes and not topology.edges
        [inventory] = tx.inventories(CASE)
        assert inventory.devices == {DEVICE, "PRIVATE"}
        assert tx.inventory(CASE, inventory.source_ref) == inventory
        assert tx.get(CASE).task.readable_devices == {DEVICE}
        case = tx.get(CASE)
    assert store.read_raw_output(
        case, observation.observation_id, "stdout", byte_range=(0, len(ADDRESS)),
    ).text == ADDRESS


@pytest.mark.parametrize("workbench", [True, False])
async def test_reads_preserve_full_archives_without_populating_graph(tmp_path, monkeypatch, workbench):
    captures = {
        "ip route": "".join(
            f"10.{i // 256}.{i % 256}.0/24 via 192.0.2.1 dev eth0\n" for i in range(500)
        ),
        "ip neigh show dev eth0": "192.0.2.1 dev eth0 lladdr 00:11:22:33:44:55 REACHABLE\n",
        "show running-config": "interface Ethernet0\n ip address 192.0.2.7 255.255.255.0\nend\n",
    }
    store = SQLiteDomainStore(tmp_path / "reads.db")
    commands = iter(captures)

    def respond(context):
        if workbench:
            topology = context["workbench"]["topology"]
            assert not topology["nodes"] and not topology["edges"]
        command = next(commands, None)
        return [read(command)] if command else [WAIT]

    _, _, reads = await run_captures(
        store, monkeypatch, respond, {DEVICE: captures}, workbench_enabled=workbench,
    )
    assert reads == [(DEVICE, command) for command in captures]
    with store.transaction(write=False) as tx:
        graph = tx.topology(CASE)
        assert not graph.nodes and not graph.edges
        observations = tx.observations(CASE)
        assert len(observations) == len(captures)
        for observation in observations:
            [raw] = observation.raw_output_refs
            assert raw.capture_complete and not raw.truncated
            assert store.raw_outputs(CASE).read_capture(
                raw.digest, raw.captured_bytes, account=lambda _: None,
            ) == captures[observation.request.args["command"]].encode()


async def test_type_conflict_identifies_operation_and_repair(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "types.db")
    node = dict(id=DEVICE, type="host", properties={"role": "host"})

    def record(value):
        return "record_topology", {
            "sources": ["task:question"], "basis": "unresolved", "note": "Role unconfirmed.", "nodes": [value],
        }

    turns = 0

    def respond(ctx):
        nonlocal turns
        turns += 1
        if turns == 1:
            assert not ctx["workbench"]["topology"]["nodes"]
            return [record(dict(node, type="device", properties={}))]
        if turns in (2, 3, 4):
            result = ctx["workbench"]["feedback"][0]["result"]
            if turns == 2:
                assert result["status"] == "UPDATED" and result["nodes_changed"] == 1
                return [record(node)]
            if turns == 3:
                [error] = result["errors"]
                assert result["status"] == "FAILED" and error["code"] == "NODE_TYPE_CONFLICT"
                assert DEVICE in error["detail"] and "device" in error["detail"]
                assert error["path"] == "nodes[0].type" and "properties" in error["guidance"]
                return [record(dict(node, type="device"))]
            assert result["status"] == "UPDATED" and result["nodes_changed"] == 1
        return [WAIT]

    await run_captures(store, monkeypatch, respond, {DEVICE: {"ip addr": ADDRESS}}, root=GDA)
    assert turns >= 4

    with store.transaction(write=False) as tx:
        corrected = tx.topology(CASE).nodes[DEVICE]
        assert corrected.type == "device" and corrected.properties["role"][0].value == "host"


async def test_inventory_neither_supports_nodes_nor_supplies_edge_endpoints(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "independent.db")
    calls = 0

    def respond(ctx):
        nonlocal calls
        calls += 1
        if calls == 1:
            with store.transaction(write=False) as tx:
                [inventory] = tx.inventories(CASE)
            assert set(ctx["readable_devices"]) == inventory.devices == {DEVICE, "OTHER"}
            return [
                ("record_topology", {
                    "sources": [inventory.source_ref], "basis": "observed",
                    "nodes": [{"id": DEVICE, "type": "device"}],
                }),
                ("record_topology", {
                    "sources": ["task:question"], "basis": "unresolved", "note": "Endpoints unknown.",
                    "relations": [{"source": DEVICE, "target": "OTHER", "relation": "possible_link"}],
                }),
            ]
        if calls == 2:
            rejected, edge = [row["result"] for row in ctx["workbench"]["feedback"]]
            assert rejected["status"] == edge["status"] == "FAILED"
            assert rejected["errors"][0]["code"] == "SOURCE_UNAVAILABLE"
            assert {error["code"] for error in edge["errors"]} == {"MISSING_ENDPOINT"}
            assert {error["path"] for error in edge["errors"]} == {"relations[0].source", "relations[0].target"}
            assert all(name in str(edge["errors"]) for name in (DEVICE, "OTHER"))
        return [WAIT]

    _, _, reads = await run_captures(
        store, monkeypatch, respond, {name: {"ip addr": ADDRESS} for name in (DEVICE, "OTHER")},
    )
    assert calls >= 2 and not reads
    with store.transaction(write=False) as tx:
        assert not tx.topology(CASE).nodes and not tx.topology(CASE).edges
