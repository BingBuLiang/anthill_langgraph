"""End-to-end vertical slice for SDO-P1 read_cli through VerificationCaseApplication."""

from __future__ import annotations

import json
from typing import TypeVar

from pydantic import BaseModel

from anthill.contracts.enums import CaseStatus

TModel = TypeVar("TModel", bound=BaseModel)

LAB = "sdo-p1-e2e"
ENDPOINT = "unix:///var/run/docker.sock"
CONTAINER_ID = "d" * 64
NODES = frozenset({"CE", "ISP"})

OSPF_NEIGHBOR_OUTPUT = json.dumps(
    {"neighbors": {"10.0.0.2": [{"nbrState": "Init/DROther", "ifaceName": "eth0"}]}}
)
OSPF_IFACE_OUTPUT = json.dumps(
    {"interfaces": {"eth0": {"ospfEnabled": True, "helloInterval": 10, "deadInterval": 40}}}
)


async def test_read_cli_vertical_slice_through_application(tmp_path, monkeypatch):
    from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

    step = 0
    observations = []
    errors = []

    def handle(request):
        nonlocal step
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        step += 1
        payload = json.loads(wire["messages"][-1]["content"])
        if step in {1, 3}:
            command = ("show ip ospf neighbor json" if step == 1
                       else "show ip ospf interface json")
            return tools_reply("read_cli", {"request": {
                "device": "CE", "command": command, "purpose": "Inspect OSPF properties.",
            }})
        if step in {2, 4}:
            observation = payload["context_pack"]["read_feedback"]["observation_id"]
            observations.append(observation)
            return tools_reply("inspect_evidence", {"request": {
                "operation": "read", "observation_ids": [observation], "stream": "stdout",
                "line": 1,
            }})
        assert step == 5
        assert payload["evidence_working_set"]
        assert all(row["observation_id"] in observations for row in payload["evidence_working_set"])
        return tools_reply("abstain", {
            "reason": "OSPF captures alone do not establish a fault mechanism.",
            "unresolved": ["The affected path is still uncertain."],
        })

    def provider(request):
        try:
            return handle(request)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await run_case(tmp_path, monkeypatch, provider)
    if errors:
        raise errors[0]
    assert result.status is CaseStatus.ABSTAINED
    assert result.partial_diagnosis["unresolved"] == ["The affected path is still uncertain."]
    with store.transaction(write=False) as tx:
        rows = tx.observations(result.case_id)
        assert {row.observation_id for row in rows} == set(observations)
        assert {row.request.args["command"] for row in rows} == {
            "show ip ospf neighbor json", "show ip ospf interface json",
        }
        assert all(row.operation == "READ_CLI" for row in rows)
    assert len({row["observation_id"] for row in events(result, "evidence_window_delivered")}) == 2
