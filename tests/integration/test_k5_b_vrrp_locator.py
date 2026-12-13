"""Track real archived VRRP source bytes and resolve only cited selector identities."""

import json
from hashlib import sha256

import pytest
from test_interaction_c0_native_wire import ROOT, diagnose, response
from test_runtime_evaluation import WAIT

from anthill.network.object_ref import ObjectRef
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


@pytest.mark.parametrize("selector", (f"vip {VIP}", "", "ipv6", "ipv4"))
async def test_vrrp_selector_preserves_canonical_instance_and_refuses_conflict(
    tmp_path, monkeypatch, selector,
):
    replay = CapturedRead([CLI])
    turns = []
    refs = []

    async def provider(body, ctx):
        turns.append(ctx)
        stage = len(turns)
        if stage == 1:
            return response(read(CLI))
        if stage == 2:
            [feedback] = ctx["workbench"]["feedback"]
            return response(("restore_evidence", {
                "observation_ids": [feedback["result"]["observation_id"]],
            }))
        if stage == 3:
            [restored] = ctx["workbench"]["feedback"]
            pin = restored["result"]["material_ref"]
            refs.append(pin)
            return response(("assert_structure", {"assertions": [{
                "subject": f"{CORE} {INTERFACE} VRRP group 5 {selector}".strip(),
                "basis_refs": [pin],
            }]}))
        if stage == 4:
            [feedback] = ctx["workbench"]["feedback"]
            [result] = feedback["result"]["assertions"]
            if selector == "ipv4":
                assert result["outcome"] == "ALREADY_EXISTS", result
            elif selector == "ipv6":
                assert result["outcome"] == "INSUFFICIENT_BASIS", result
                assert result["code"] == "STRUCTURAL_SUBJECT_NOT_ESTABLISHED"
            else:
                assert result["outcome"] == "AMBIGUOUS_SUBJECT", result
        return response(WAIT)

    result, store, _ = await diagnose(
        tmp_path, monkeypatch, replay.environment(), scenario(), provider,
    )
    assert replay.calls == [CLI] and len(turns) >= 4
    with store.transaction(write=False) as tx:
        g = tx.topology(result.case_id)
        identifier = g.node_id(ObjectRef(object_type="VRRP_INSTANCE", identity={
            "device": CORE, "interface": INTERFACE, "vrid": "5", "family": "ipv4",
        }))
        assert g.nodes[identifier].attributes["virtual_ip"] == VIP
        [observation] = tx.observations(result.case_id)
        assert observation.raw_output_refs[0].digest == sha256(replay.captures[CLI]).hexdigest()
