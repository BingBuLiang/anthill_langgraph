"""Replay archived Q37 decisions against the current Host and mock SDK transport."""

import json
import os
from collections import Counter
from pathlib import Path

import pytest
from test_ca_a_structural_discovery import RecordedInventory, query, run_captures
from test_runtime_evaluation import CASE, GDA, HVA, WAIT
from test_structural_assertions_k4 import SCOPING

from anthill.ctbench.client import HTTPReply
from anthill.evidence.raw_outputs import RawOutputStore
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

ROOT = Path(os.getenv("ANTHILL_TRACE_ROOT", ".anthill/ctbench")) / "20261229-110626-Q37-openai"
CLIENT = "EMPLOYEE_WIFI_CLIENT02"
GATEWAY = "BJHQ_CSR1000V_GW_01"


def sdk(n, kind="request"):
    return json.loads((ROOT / f"sdk/{n:04}-{kind}.json").read_bytes())["body"]


def context(wire):
    return json.loads(wire["messages"][-1]["content"])


def captures():
    case = context(sdk(24))["events"][0]["message"]["case_id"]
    raw = RawOutputStore(ROOT / "state.sqlite3.raw_outputs", case)
    commands = {}
    with SQLiteDomainStore(ROOT / "state.sqlite3", read_only=True).transaction(write=False) as tx:
        for row in tx.observations(case)[:29]:
            text = None
            if row.outputs:
                stream, = row.outputs
                text = raw.read_capture(
                    stream.digest, stream.captured_bytes, account=lambda _: None,
                )
                text = text.decode()
            else:
                assert row.error == "CTBENCH_CLI_ERROR"
            commands.setdefault(row.device, {})[row.command] = text
    return commands


def check(view, root, count, ids):
    assert not {"nodes", "edges"} & view.keys()
    [component] = view["components"]
    assert component["root"] == component["members"][0]["id"] == root
    members = {m["id"]: m for m in component["members"]}
    assert len(members) == len(component["members"]) == count
    incidents = [n for m in members.values() for group in m["neighbors"].values() for n in group]
    assert Counter(n["edge"] for n in incidents) == {k: 2 for k in ids}
    assert Counter(n["edge"] for n in incidents if "supports" in n) == {k: 1 for k in ids}
    return members


@pytest.mark.skipif(not ROOT.is_dir(), reason="Private Q37 archive unavailable")
async def test_topology_projection_q37(tmp_path, monkeypatch):
    commands = captures()
    request = RecordedInventory.request

    async def offline(self, path, payload=None):
        if (path.endswith("/execute")
                and commands[payload["device_name"]][payload["command"]] is None):
            body = dict(device_name=payload["device_name"], command_executed=payload["command"],
                        result="")
            return HTTPReply(status=422, body=json.dumps(body).encode())
        return await request(self, path, payload)

    monkeypatch.setattr(RecordedInventory, "request", offline)
    store = SQLiteDomainStore(tmp_path / "case.db")
    turns = Counter()
    submitted = []

    def respond(c):
        role = c["capability"]
        turns[role] += 1
        n = turns[role]
        # The first query can race the feature update from the last GDA batch.
        if role == HVA:
            return [query(node="FW_01")] if n <= 2 else [WAIT]
        if n > (19 if role == SCOPING else 4):
            return [WAIT]
        msg = sdk(n if role == SCOPING else n + 19, "response")["choices"][0]["message"]
        return [(f["name"], json.loads(f["arguments"]))
                for call in msg["tool_calls"] if (f := call["function"])]

    await run_captures(store, monkeypatch, respond, commands, root=SCOPING,
                       question=context(sdk(19))["task"], submitted=submitted)
    all_edges = {f"e{i}" for i in range(1, 14)}
    for role, n, name in [(SCOPING, 19, "scoping"), (GDA, 1, "gda"), (GDA, 4, "gda23"),
                          (HVA, 1, "hva"), (HVA, 2, "first-query"), (HVA, 3, "query")]:
        wire = [w for w in submitted if context(w)["capability"] == role][n - 1]
        (tmp_path / f"{name}.json").write_text(json.dumps(wire, ensure_ascii=False))
        projection = context(wire)["projection"]
        view = projection["topology"]
        if role != HVA:
            assert view["root_basis"] == "question_mention"
            check(view, CLIENT, 10, all_edges)
            continue
        members = check(view, GATEWAY, 4, {"e4", "e7", "e8"})
        assert view["root_basis"] == "hypothesis_target"
        gw = members[GATEWAY]
        assert [p["local_port"] for p in gw["neighbors"]["physical_link"]] == ["Gi1", "Gi2", "Gi3"]
        values = ["ETH_TRUNK", "INTERFACE", "NAT", "OSPF"]
        if n > 1:
            # GDA's turn 23 confirms more lines of O22 after the first HVA input.
            values += ["ACL", "BGP", "IP_PREFIX", "ROUTE_POLICY", "STATIC_ROUTE"]
        assert gw["properties"]["observed_features"] == [
            dict(values=sorted(values), basis="observed", sources=["O22"])
        ]
        if n == 1:
            assert not set(projection["material_refs"]) & {"FW_01", "FW_02", "e4", "e7", "e8"}
        if name == "query":
            result = json.loads(wire["messages"][-2]["content"])
            assert result["status"] == "SUCCEEDED" and not result["truncated"]
            check(result, "FW_01", 4, {"e2", "e7", "e10"})
    with store.transaction(write=False) as tx:
        last = [e for e in tx.diagnosis_events(CASE)
                if e["kind"] == "action" and e["name"] == "query_topology"][-1]
        assert last["runtime_facts"]["selection_version"]
        assert "components" not in last["feedback"]
        assert {e["id"] for e in last["feedback"]["edges"]} == {"e2", "e7", "e10"}
        (tmp_path / "raw-query.json").write_text(json.dumps(last["feedback"], ensure_ascii=False))
