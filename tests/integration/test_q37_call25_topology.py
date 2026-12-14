"""Q37 archived SDK calls replayed against the original read-only CTBench responses."""

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import UUID

import pytest
from test_runtime_evaluation import WAIT, diagnose, feedback_from_wire

from anthill.ctbench import session
from anthill.ctbench.client import HTTPReply
from anthill.host.history import material_delivered
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.raw_outputs import RawOutputStore
from anthill.network.reads import READ_CLI


async def test_q37_call25_original_operations(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    archive = (
        Path(os.environ.get("ANTHILL_TRACE_ROOT", root / ".anthill/ctbench"))
        / "20261214-152106-Q37-RCA1-error"
    )
    path = archive / "state.sqlite3"
    if not path.is_file():
        pytest.skip("Optional Q37 Call 25 archive unavailable")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        (case_id,) = db.execute("SELECT case_id FROM cases").fetchone()
        rows = [
            json.loads(r) for (r,) in db.execute("SELECT payload FROM observations ORDER BY rowid")
        ]
    raw = RawOutputStore(archive / "state.sqlite3.raw_outputs", case_id)
    batches = []
    for n in range(1, 26):
        reply = json.loads((archive / f"sdk/{n:04d}-response.json").read_bytes())["body"]
        batches.append(reply["choices"][0]["message"]["tool_calls"])
    first = json.loads((archive / "sdk/0001-request.json").read_bytes())["body"]
    initial = json.loads(first["messages"][-1]["content"])
    [call] = batches[-1]
    assert call["function"]["name"] == "assert_structure"
    ops = json.loads(call["function"]["arguments"])["operations"]
    assert len(ops) == 16
    refs = {pin for op in ops for pin in op["sources"]}
    assert len(refs) == 13
    names = {name: name for name in initial["readable_devices"]}
    replies = []
    for row in rows:
        data = row["payload"]
        blob = raw.read_capture(
            data["http_body_sha256"], data["http_body_bytes"], account=lambda _: None
        )
        names[row["device"]] = json.loads(blob)["device_name"]
        replies.append(HTTPReply(data["http_status"], blob))

    class Captures:
        index = 0

        async def request(self, route, payload=None):
            if route == "/ip/health":
                return HTTPReply(200, b'{"status":"ok"}')
            if route.endswith("get_devices_list"):
                return HTTPReply(
                    200,
                    json.dumps(
                        dict(
                            status="success",
                            question_id=37,
                            devices=list(names.values()),
                            device_count=len(names),
                        )
                    ).encode(),
                )
            assert route == "/ip/api/agent/execute"
            row = rows[self.index]
            assert payload["device_name"] == names[row["device"]]
            assert payload["command"] == row["payload"]["executed_command"]
            self.index += 1
            return replies[self.index - 1]

    client = Captures()
    env = session.CTBenchEnvironment.from_captures(client, 37, root / "CTBench_question/37")
    # Reproduce the archived observation identities for the exact span hashes.
    # All bytes, authority checks, spans and recipient confirmations run afresh.
    ids = iter(
        [
            UUID(rows[0]["payload"]["config_epoch"].split(":")[-1]),
            *(UUID(r["observation_id"].removeprefix("obs:")) for r in rows),
        ]
    )
    monkeypatch.setattr(session, "uuid4", lambda: next(ids))
    store = SQLiteDomainStore(tmp_path / "q37.db")
    wires = []

    def respond(ctx):
        n = len(wires)
        graph = ctx["workbench"]["topology"]
        pins = [ref for ref in ctx["workbench"]["material_refs"] if ref.startswith("topology:")]
        assert ctx["readable_devices"] == initial["readable_devices"]
        if n <= 25:
            assert not graph["nodes"] and not graph["edges"] and not pins
            assert graph["omitted_nodes"] == graph["omitted_edges"] == 0
        if n == 25:
            with store.transaction(write=False) as tx:
                actor = ctx["instance_handle"]
                assert not tx.topology(case_id).nodes
                assert tx.inventories(case_id)[0].devices == set(names)
                assert refs <= material_delivered(tx, case_id, actor)
                assert refs <= {
                    pin
                    for _, e in tx.actor_events(case_id, actor, kinds=("material_delivered",))
                    for pin in e.get("raw_spans", ())
                }
        if n == 26:
            [feedback] = feedback_from_wire(ctx, wires[-1])
            results = feedback["result"]["operations"]
            assert [r["index"] for r in results] == list(range(16))
            assert all(r["ok"] and r["changed"] for r in results)
            assert len(graph["nodes"]) == len(graph["edges"]) == 8
            assert len(pins) == 16
            assert {node["id"] for node in graph["nodes"] if node["type"] == "host"} == {
                "EMPLOYEE_WIFI_CLIENT02",
                "GOOGLEWEBSERVER01",
            }
        return [WAIT]

    def replay(ctx, payload):
        if len(wires) <= len(batches):
            payload["choices"][0]["message"]["tool_calls"] = batches[len(wires) - 1]

    await diagnose(
        store,
        monkeypatch,
        respond,
        submitted=wires,
        wire_reply=replay,
        case_id=case_id,
        root=initial["capability"],
        question=initial["task"],
        environment=env,
        allow_model_raw_output=True,
        capabilities=CapabilityRegistry(()),
        host_policy=HostPolicy(
            readable_devices=frozenset(names), allowed_operations=frozenset({READ_CLI})
        ),
    )
    assert len(wires) >= 26 and client.index == 30
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        saved = tx.topology(case_id)
        assert len(saved.nodes) == len(saved.edges) == 8
        for op in ops[:8]:
            node = saved.nodes[op["id"]]
            assert node.type == op["type"]
            [support] = node.supports
            assert support.sources == op["sources"]
        [event] = [e for e in tx.diagnosis_events(case_id) if e.get("name") == "assert_structure"]
        assert tx.turn(case_id, event["turn"])[1]["tool_calls"] == [call]
