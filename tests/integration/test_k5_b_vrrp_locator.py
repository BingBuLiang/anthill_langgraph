"""Track real archived VRRP source bytes and resolve only cited selector identities."""

import json
from hashlib import sha256

from test_interaction_c0_native_wire import ROOT, diagnose, response
from test_runtime_evaluation import WAIT

from anthill.ctbench import CTBenchCase
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment

CAPTURES = ROOT / "CTBench_question/37"
CORE = "CORE_SW_01"
CLI = "display vrrp verbose"
INTERFACE = "Vlanif110"
VIP = "10.1.110.254"


class CapturedRead:
    def __init__(self, commands):
        self.commands = tuple(commands)
        self.captures = {
            name: (CAPTURES / "Core_SW_01" / (name.replace(" ", "_") + ".txt")).read_bytes()
            for name in self.commands
        }
        self.calls = []

    def environment(self):
        return CTBenchEnvironment(
            self, 37, {CORE: self.commands}, replay_platforms={CORE: "huawei-vrp-ctbench"},
        )

    async def request(self, path, payload=None):
        if path == "/ip/health":
            body = {"status": "ok"}
        elif path.endswith("get_devices_list"):
            body = {"status": "success", "question_id": 37, "devices": [CORE], "device_count": 1}
        else:
            command = payload["command"]
            assert payload["device_name"] == CORE and command in self.commands
            self.calls.append(command)
            body = {"status": "success", "device_name": CORE, "command_executed": command,
                    "result": self.captures[command].decode()}
        return HTTPReply(200, json.dumps(body).encode())


def scenario():
    return CTBenchCase(
        37, "offline-structural-capture", f"A destination is unreachable from {CORE}.",
    )


def read(command):
    return "read_cli", {"device": CORE, "command": command, "purpose": "Inspect the local record."}


async def test_vrrp_capture_remains_accessible_to_explicit_property_write(tmp_path, monkeypatch):
    replay = CapturedRead([CLI])
    turns = []

    async def provider(body, ctx):
        from test_runtime_evaluation import feedback_from_wire
        turns.append(ctx)
        if len(turns) == 1:
            return response(read(CLI))
        if len(turns) == 2:
            [read_event] = feedback_from_wire(ctx, body)
            return response(("read_observation", {
                "observation": read_event["result"]["observation_id"],
                "byte_range": [0, len(replay.captures[CLI])],
            }))
        if len(turns) == 3:
            [restored] = feedback_from_wire(ctx, body)
            return response(("record_topology", {
                "sources": [restored["result"]["material_ref"]], "basis": "observed",
                "nodes": [{
                    "id": f"{CORE}/{INTERFACE}", "type": "interface", "properties": {"virtual_ip": VIP},
                }],
            }))
        return response(WAIT)

    result, store, _ = await diagnose(tmp_path, monkeypatch, replay.environment(), scenario(), provider)
    with store.transaction(write=False) as tx:
        node = tx.topology(result.case_id).nodes[f"{CORE}/{INTERFACE}"]
        [record] = node.properties["virtual_ip"]
        assert record.value == VIP
        [observation] = tx.observations(result.case_id)
        span = tx.span(result.case_id, record.sources[0])
        assert span.observation_id == observation.observation_id
        assert (span.start_byte, span.end_byte) == (0, len(replay.captures[CLI]))
        assert observation.raw_output_refs[0].digest == sha256(replay.captures[CLI]).hexdigest()
