"""Read-only VRP evidence derivation through the offline archive and Runtime handoff."""

import json

import pytest
from collections import Counter
from pathlib import Path

from test_p30_nested_resource_budget import SCOPE
from test_runtime_evaluation import CASE, GDA, WAIT, diagnose

from anthill.host.resources import BudgetResource
from anthill.network.reads import READ_CLI
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.vrp_topology import parse_vrp_topology, vrp_facts

ROOT = Path(__file__).resolve().parents[2]
CAPTURES = ROOT / "CTBench_question" / "1"


def capture(device, command):
    return (CAPTURES / device / (command.replace(" ", "_") + ".txt")).read_bytes()


def test_real_vrp_ranges_and_explicit_relations():
    local = "CORE_SW_01"
    for command in (
        "display interface brief", "display ip interface brief", "display vrrp verbose",
        "display vlan",
    ):
        stdout = capture(local, command)
        facts = parse_vrp_topology(local, command, stdout)
        assert facts
        for fact in facts:
            assert all(0 <= start < end <= len(stdout) for start, end in fact.ranges)
            assert fact.object.identity["device"] == local
        if command == "display interface brief":
            ge7, = (fact for fact in facts if fact.object.identity.get("name") == "GE1/0/7")
            assert ge7.attributes["physical_state"] == ge7.attributes["protocol_state"] == "down"
            assert ge7.attributes["physical_marker"] is None
        if command == "display ip interface brief":
            vif, = (fact for fact in facts if fact.object.identity.get("name") == "Vlanif120")
            assert vif.attributes["reported_ip_prefix"] == "10.1.120.253/24"
        if command == "display vlan":
            tagged = [
                fact for fact in facts
                if fact.binding and fact.object.identity.get("vlan_id") == "120"
            ]
            assert {fact.interface for fact in tagged} == {
                "Eth-Trunk1", *(f"GE1/0/{i}" for i in range(3, 8)),
            }
            ge7, = (fact for fact in tagged if fact.interface == "GE1/0/7")
            assert ge7.attributes == {"tagging": "tagged", "reported_port_state": "down"}
            assert len(ge7.ranges) == 2
            first, second = (stdout[start:end] for start, end in ge7.ranges)
            assert b"120" in first and b"TG:" in first and b"GE1/0/7(D)" in second
            assert any(fact.attributes.get("tagging") == "untagged" for fact in facts)
        if command == "display vrrp verbose":
            assert sum(fact.binding == "vrrp_interface" for fact in facts) == 6
            assert all("master_priority" not in fact.attributes for fact in facts)
            vif = [fact for fact in facts if fact.object.identity.get("interface") == "Vlanif120"]
            assert any(fact.attributes == {"state": "Master"} for fact in vif)
            assert any(fact.attributes == {"effective_priority": 120} for fact in vif)
    full_config = capture(local, "display current-configuration")
    command = "display current-configuration interface Vlanif120"
    start = full_config.index(b"interface Vlanif120")
    section = full_config[start:full_config.index(b"#", start)]
    assert not parse_vrp_topology(local, command, full_config)
    scoped_facts = parse_vrp_topology(local, command, section)
    configured, = (fact for fact in scoped_facts if fact.binding)
    assert configured.interface == "Vlanif120" and configured.configured
    assert any(fact.object == configured.object and fact.attributes == {"configured_priority": 120}
               for fact in scoped_facts)
    assert all(fact.object.identity.get("name", "Vlanif120") == "Vlanif120"
               for fact in scoped_facts)
    assert not parse_vrp_topology(local, "display ospf lsdb", capture(local, "display ospf lsdb"))


@pytest.mark.parametrize(("number", "expected"), [(1, 0), (37, 6)])
async def test_vrp_real_capture_preserves_facts_without_writing_topology(tmp_path, monkeypatch, number, expected):
    device, command = "CORE_SW_01", "display vrrp verbose"
    folder = CAPTURES.parent / str(number)
    stdout = (folder / device / "display_vrrp_verbose.txt").read_bytes().decode()
    physical = []
    turns = Counter()

    class Replay:
        async def request(self, path, payload=None):
            if path.endswith("health"):
                reply = {"status": "ok"}
            elif path.endswith("get_devices_list"):
                reply = {
                    "status": "success", "question_id": number,
                    "devices": list(env.command_catalog), "device_count": len(env.command_catalog),
                }
            else:
                assert payload["device_name"] == device and payload["command"] == command
                physical.append(command)
                reply = {"status": "success", "device_name": device,
                         "command_executed": command, "result": stdout}
            return HTTPReply(200, json.dumps(reply).encode())

    def respond(ctx):
        capability = ctx["capability"]
        turns[capability] += 1
        if capability == SCOPE:
            if turns[capability] == 1:
                return [("read_cli", {
                    "device": device, "command": command,
                    "purpose": "Inspect recorded local state.",
                })]
            [read] = ctx["workbench"]["feedback"]
            assert read["result"]["physical_reads"] == 1
            with store.transaction(write=False) as tx:
                assert not tx.topology(CASE).edges
            return [("handoff", {"receiver": GDA, "content": "Only local state was observed."}), WAIT]
        if turns[capability] == 1:
            [handoff] = [row["message"] for row in ctx["events"] if "message" in row]
            assert handoff["content"] == "Only local state was observed."
            assert not ctx["workbench"]["feedback"]
            assert stdout.splitlines()[0] not in json.dumps(ctx)
        return [WAIT]

    env = CTBenchEnvironment.from_captures(Replay(), number, folder)
    assert (device in env.replay_platforms) == bool(expected)
    store = SQLiteDomainStore(tmp_path / "vrp.db")
    await diagnose(
        store, monkeypatch, respond, root=SCOPE, allow_model_raw_output=True,
        environment=env,
        host_policy=HostPolicy(readable_devices=frozenset({device}),
                               allowed_operations=frozenset({READ_CLI})),
        question=f"VRRP service from {device} is unreachable.",
    )
    assert physical == [command]
    with store.transaction(write=False) as tx:
        graph = tx.topology(CASE)
        assert not graph.nodes and not graph.edges
        [inventory] = tx.inventories(CASE)
        assert inventory.devices == set(env.command_catalog)
        assert tx.get(CASE).task.readable_devices == {device}
        [observation] = tx.observations(CASE)
        assert sum(f.binding == "vrrp_interface" for f in vrp_facts(observation).values()) == expected
        assert sum(row.fact["kind"] == "raw_cli" for row in tx.evidence(CASE)) == 1
        assert tx.budget(CASE)[1].used[BudgetResource.NETWORK_READ] == 1
        assert tx.handoff_count(CASE) == 1
        saved = tx.get(CASE)
    window = store.read_raw_output(
        saved, observation.observation_id, "stdout", byte_range=(0, len(stdout.encode())),
    )
    assert window.text == stdout
