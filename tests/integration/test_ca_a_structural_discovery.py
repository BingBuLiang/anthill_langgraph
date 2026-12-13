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


def query(mode, **args):
    return "query_topology", {"mode": mode, **args}


def read(command, device=DEVICE):
    return "read_cli", {"device": device, "command": command, "purpose": "Review an offline fixture record."}


@pytest.mark.parametrize("root", [GDA, "diagnosis.scoping"])
async def test_only_authorized_real_capture_can_refine_a_prior_empty_topology_query(
    root, tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "structure.db")
    n = 0

    def respond(context):
        nonlocal n
        n += 1
        feedback = context["workbench"]["feedback"]
        if n == 1:
            return [query("FIND_ADDRESS", address="192.0.2.7")]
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
            return [query("FIND_ADDRESS", address="192.0.2.7")]
        if n == 5:
            [lookup] = feedback
            assert lookup["outcome"] == "EXECUTED"
            assert lookup["result"]["nodes"]
            assert "192.0.2.7" in str(lookup["result"])
        return [WAIT]

    result, _, reads = await run_captures(
        store, monkeypatch, respond, {DEVICE: {"ip addr": ADDRESS}, "PRIVATE": {"ip addr": ADDRESS}},
        readable={DEVICE}, root=root,
    )
    assert result.status is CaseStatus.STOPPED and reads == [(DEVICE, "ip addr")]
    with store.transaction(write=False) as tx:
        assert tx.budget(CASE, "execution")[1].used[BudgetResource.NETWORK_READ] == 1
        [observation] = tx.observations(CASE)
        assert observation.device == DEVICE
        topology = tx.topology(CASE)
        assert any(node.object.identity["device"] == DEVICE for node in topology.nodes.values())
        assert all(node.object.identity["device"] != "PRIVATE" for node in topology.nodes.values())
