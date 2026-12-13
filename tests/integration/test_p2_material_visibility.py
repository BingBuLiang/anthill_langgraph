"""Captured evidence is not a wire receipt until an authorized restore is delivered."""

import json
from collections import Counter

import pytest
from test_runtime_evaluation import CASE, WAIT, diagnose

from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.host.policy import HostPolicy
from anthill.host.report_authority import material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import CapabilityRegistry

MARKER = "The local sample contains 41 records."
COMMAND = "display interface brief"
READ = ("read_cli", {"device": "EXAMPLE", "command": COMMAND, "purpose": "Inspect local state."})
READ_POLICY = HostPolicy(
    readable_devices=frozenset({"EXAMPLE"}), allowed_operations=frozenset({READ_CLI}),
)


class Replay:
    def __init__(self):
        self.reads = 0

    def environment(self):
        return CTBenchEnvironment(self, 98, {"EXAMPLE": (COMMAND,)})

    async def request(self, path, payload=None):
        if path == "/ip/health":
            body = {"status": "ok"}
        elif path.endswith("get_devices_list"):
            body = {"status": "success", "question_id": 98, "devices": ["EXAMPLE"],
                    "device_count": 1}
        else:
            assert (payload["device_name"], payload["command"]) == ("EXAMPLE", COMMAND)
            self.reads += 1
            body = {"status": "success", "device_name": "EXAMPLE", "command_executed": COMMAND,
                    "result": MARKER + "\n"}
        return HTTPReply(200, json.dumps(body).encode())


@pytest.mark.parametrize("allow_raw", (False, True))
async def test_archive_locator_differs_from_authorized_restored_material(
    tmp_path, monkeypatch, allow_raw,
):
    replay = Replay()
    store = SQLiteDomainStore(tmp_path / "visibility.db")
    counts = Counter()
    refs = []

    def respond(ctx):
        actor = ctx["instance_handle"]
        counts[actor] += 1
        stage = counts[actor]
        if stage == 1:
            return [READ]
        if stage == 2:
            assert MARKER not in str(ctx)
            with store.transaction(write=False) as tx:
                [observation] = tx.observations(CASE)
                assert observation.raw_output_refs and observation.observation_id not in (
                    material_delivered(tx, CASE, actor)
                )
            return [("restore_evidence", {"observation_ids": [observation.observation_id]})]
        if stage == 3:
            [feedback] = ctx["workbench"]["feedback"]
            if allow_raw:
                pin = feedback["result"]["material_ref"]
                assert pin.startswith("span:") and MARKER in feedback["result"]["text"]
                assert pin in ctx["workbench"]["material_refs"]
                refs.append(pin)
            else:
                assert feedback["outcome"] == "REJECTED"
                assert MARKER not in str(ctx)
        return [WAIT]

    _, wires = await diagnose(
        store, monkeypatch, respond, environment=replay.environment(),
        host_policy=READ_POLICY, capabilities=CapabilityRegistry(()),
        allow_model_raw_output=allow_raw,
    )
    assert replay.reads == 1 and bool(refs) == allow_raw
    actor = wires[0]["instance_handle"]
    with store.transaction(write=False) as tx:
        assert refs == list(set(refs) & material_delivered(tx, CASE, actor))
        ledger = tx.budget(CASE, "execution")[1]
        assert ledger.used[BudgetResource.NETWORK_READ] == 1
        assert bool(ledger.used.get(BudgetResource.MODEL_RAW_BYTES)) == allow_raw
