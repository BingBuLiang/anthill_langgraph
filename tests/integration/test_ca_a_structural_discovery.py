"""Evidence-backed structural discovery at the current production Case and SDK boundary."""

import json


from anthill.network.reads import READ_CLI
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.host.policy import HostPolicy
from anthill.network.capabilities import CapabilityRegistry

from test_runtime_evaluation import diagnose

DEVICE = "EXAMPLE"
ADDRESS = """1: lo: <UP>
2: eth0: <UP>
    link/ether 00:11:22:33:44:55
    inet 192.0.2.7/24 scope global eth0
"""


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
