"""Replay of an authorized static command after unsafe requests shows no fallback I/O."""

from collections import Counter

from test_runtime_evaluation import CASE, GDA, WAIT, diagnose
from test_structural_assertions_k4 import SCOPING, records

from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.host.policy import HostPolicy
from anthill.host.resources import BudgetResource
from anthill.infrastructure.diagnosis_trace import recover_diagnosis_trace
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.reads import READ_CLI


async def test_catalog_denials_do_not_fall_back_to_a_physical_read(tmp_path, monkeypatch):
    import json

    command = "display current-configuration"
    config = "interface Vlanif20\n description local-service\n#\nreturn"
    actual = []
    turns = Counter()
    note = "Local configuration was read; the remote service path remains unverified."

    class Replay:
        async def request(self, path, payload=None):
            if path.endswith("health"):
                body = {"status": "ok"}
            elif path.endswith("get_devices_list"):
                body = {"status": "success", "question_id": 1,
                        "devices": ["EXAMPLE"], "device_count": 1}
            else:
                assert payload["device_name"] == "EXAMPLE" and payload["command"] == command
                actual.append(command)
                body = {"status": "success", "device_name": "EXAMPLE",
                        "command_executed": command, "result": config}
            return HTTPReply(200, json.dumps(body).encode())

    def read(action):
        return "read_cli", {"device": "EXAMPLE", "command": action, "purpose": "Inspect replay."}

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        if role == SCOPING:
            if turns[role] == 1:
                return [read(command + " | include label"), read("display acl | include label")]
            if turns[role] == 2:
                assert not actual
                assert all(row["outcome"] == "REJECTED" for row in ctx["workbench"]["feedback"])
                return [read(command)]
            return [("handoff", {"receiver": GDA, "content": note}), WAIT]
        if turns[role] == 1:
            assert ctx["events"][0]["message"]["content"] == note
            assert config not in str(ctx)
        return [WAIT]

    store = SQLiteDomainStore(tmp_path / "case.db")
    await diagnose(
        store, monkeypatch, respond, root=SCOPING,
        environment=CTBenchEnvironment(Replay(), 1, {"EXAMPLE": (command,)}),
        host_policy=HostPolicy(readable_devices=frozenset({"EXAMPLE"}),
                               allowed_operations=frozenset({READ_CLI})),
    )
    assert actual == [command]
    assert [e["outcome"] for e in records(store, "read_cli")] == [
        "REJECTED", "REJECTED", "EXECUTED",
    ]
    restored = recover_diagnosis_trace(SQLiteDomainStore(store.path, read_only=True), CASE)
    assert restored["messages"][0]["content"] == note
    assert restored["budgets"]["execution"]["used"][BudgetResource.NETWORK_READ.value] == 1
    assert actual == [command]
