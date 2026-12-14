"""Q37 archived SDK calls replayed against the original read-only CTBench responses."""

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from test_runtime_evaluation import GDA, WAIT, diagnose, feedback_from_wire
from test_q1_result_contract import (
    _archived_save_args, _flatten_archived_result, _reexpress_archived_locations,
)

from anthill.ctbench import session
from anthill.ctbench.client import HTTPReply
from anthill.host import loop
from anthill.host.history import delivered_messages, material_delivered
from anthill.host.report_authority import formal_reports
from anthill.host.policy import HostPolicy
from anthill.host.resources import BudgetResource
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
        (case_data,) = db.execute("SELECT payload FROM cases").fetchone()
        (ledger,) = db.execute("SELECT payload FROM budget_ledgers").fetchone()
        original_turns = [UUID(turn) for turn, in db.execute("SELECT turn FROM model_turns ORDER BY rowid")]
        rows = [
            json.loads(r) for (r,) in db.execute("SELECT payload FROM observations ORDER BY rowid")
        ]
    raw = RawOutputStore(archive / "state.sqlite3.raw_outputs", case_id)
    batches = []
    for n in range(1, 39):
        reply = json.loads((archive / f"sdk/{n:04d}-response.json").read_bytes())["body"]
        batches.append(reply["choices"][0]["message"]["tool_calls"])
    # Only calls 30, 31 and 38 carry archived cognition inputs. Preserve the
    # original targets, including the unresolved cross-call local reference.
    hypothesis, first_claims = batches[29]
    func = hypothesis["function"]
    assert func["name"] == "propose_hypotheses"
    data = json.loads(func["arguments"])
    [hyp] = data["hypotheses"]
    local_target = hyp.pop("ref")
    hyp["sources"] = hyp.pop("basis_refs")
    func.update(name="record_hypotheses", arguments=json.dumps(data))
    for item in (first_claims, batches[30][0], batches[37][0]):
        func = item["function"]
        assert func["name"] == "submit_claims"
        data = json.loads(func["arguments"])
        if item is first_claims:
            assert {edge["target_ref"] for edge in data["relations"]} == {local_target}
        for claim in data["claims"]:
            claim["name"] = claim.pop("ref").removeprefix("local:")
            claim["sources"] = claim.pop("basis_refs")
        for edge in data["relations"]:
            edge["source"] = edge.pop("source_ref")
            edge["target"] = edge.pop("target_ref")
        func.update(name="record_claims", arguments=json.dumps(data))
    request = batches[30][1]["function"]
    assert request["name"] == "request"
    args = json.loads(request["arguments"])
    [target] = args.pop("references")
    assert target.startswith("hyp:")
    request["arguments"] = json.dumps({**args, "targets": [target]})
    first = json.loads((archive / "sdk/0001-request.json").read_bytes())["body"]
    initial = json.loads(first["messages"][-1]["content"])
    [call] = batches[24]
    assert call["function"]["name"] == "assert_structure"
    ops = json.loads(call["function"]["arguments"])["operations"]
    assert len(ops) == 16
    refs = {pin for op in ops for pin in op["sources"]}
    assert len(refs) == 13
    # Preserve the archived order and per-item support. The original call, including
    # its operation tags, stays intact; only the mock response uses today's schema.
    translated = []
    for i, op in enumerate(ops):
        group = {"upsert_node": "nodes", "add_edge": "relations"}[op["op"]]
        support = {key: op[key] for key in ("sources", "basis", "note") if key in op}
        item = {key: value for key, value in op.items() if key not in support and key != "op"}
        translated.append({
            "type": "function", "id": f"{call['id']}_{i}",
            "function": {"name": "record_topology", "arguments": json.dumps({**support, group: [item]})},
        })
    batches[24] = translated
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
    # Calls 14–16 all failed. Resume the remaining original exploration as a
    # directed request, preserving the archived IDs for all original actions.
    turns = iter([*original_turns[:16], uuid4(), uuid4(), *original_turns[16:]])
    monkeypatch.setattr(loop, "uuid4", lambda: next(turns))
    wires = []

    def archived_args(number):
        body = json.loads((archive / f"sdk/{number:04d}-response.json").read_bytes())["body"]
        [tool] = body["choices"][0]["message"]["tool_calls"]
        return json.loads(tool["function"]["arguments"])

    # Exercise the recorded judgment, without asking a model for a new verdict.
    attempts = [archived_args(i)["evaluation"] for i in range(39, 43)]
    assert [len(item["content"]) for item in attempts] == [2220, 1632, 1627, 1161]
    original = attempts[-1]
    old_report = archived_args(43)
    old_wire = json.loads((archive / "sdk/0044-request.json").read_bytes())["body"]
    before = json.loads(old_wire["messages"][-1]["content"])
    assert len(old_report["content"]) == 2276
    assert before["events"][0]["message"]["content"] == old_report["content"]
    assert before["workbench"]["evaluations"][0]["content"] == original["content"]
    claims = [pin for pin in original["references"] if pin.startswith("claim:")]
    spans = set(original["references"]) - set(claims)
    assert len(claims) == 3 and len(spans) == 8
    reason = original["content"]
    review = {key: original[key] for key in ("target_ref", "coverage", "verdict")}
    review.update(reason=reason, references=claims)

    def respond(ctx):
        n = len(wires)
        if n == 17:
            assert ctx["handoff"]["reason_code"] == "SCOPING_STALLED"
            return [("handoff", {"receiver": GDA, "content": "Topology remains unresolved."})]
        if n == 18:
            assert ctx["capability"] == GDA and ctx["events"][0]["message"]["primitive"] == "HANDOFF"
            return [("request", {"receiver": initial["capability"],
                                 "content": "Check the remaining structure."}), WAIT]
        if n > 18:
            n -= 2
        if 17 <= n <= 26:
            assert ctx["inbound"] and "handoff" not in ctx
        assert "evaluations" not in ctx["workbench"]
        assert all(t["function"]["name"] != "evaluate_independently" for t in wires[-1]["tools"])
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
            feedback = feedback_from_wire(ctx, wires[-1])
            assert [r["ordinal"] for r in feedback] == list(range(16))
            assert all(r["result"]["status"] == "UPDATED" for r in feedback)
            assert all(r["result"]["nodes_changed"] == 1 for r in feedback[:8])
            assert all(r["result"]["relations_changed"] == 1 for r in feedback[8:])
            assert len(graph["nodes"]) == len(graph["edges"]) == 8
            assert len(pins) == 16
            assert {node["id"] for node in graph["nodes"] if node["type"] == "host"} == {
                "EMPLOYEE_WIFI_CLIENT02",
                "GOOGLEWEBSERVER01",
            }
            message = archived_args(26)
            assert message.pop("receiver") == GDA
            return [("report", message), WAIT]
        if n == 27:
            assert ctx["events"][0]["message"]["primitive"] == "REPORT"
        if n == 31:
            # Anonymous proposals receive a Host ID. Use its actual delivered version.
            [current] = feedback_from_wire(ctx, wires[-1])[0]["result"]["hypotheses"]
            previous = target.split("@")[0]
            for batch in batches[30:]:
                for item in batch:
                    func = item["function"]
                    func["arguments"] = func["arguments"].replace(previous, current.split("@")[0])
            review["target_ref"] = current
        if n == 39:
            assert ctx["capability"] == "diagnosis.verifier"
            schema = next(t["function"]["parameters"] for t in wires[-1]["tools"]
                          if t["function"]["name"] == "report")
            fields = schema["properties"]["reviews"]["items"]
            assert set(fields["required"]) == set(review) - {"target_ref"}
            assert "maxLength" not in fields["properties"]["reason"]
            [created] = feedback_from_wire(ctx, wires[-1])
            assert created["result"]["claims"] == claims
            [rid] = ctx["inbound"]
            return [("report", {"request_id": rid, "reviews": [review]}), WAIT]
        if n == 40:
            assert ctx["capability"] == "diagnosis.general"
            [event] = ctx["events"]
            report = event["message"]
            assert report["reviews"] == [review] and "content" not in report
            assert sum((m.get("content") or "").count(reason) for m in wires[-1]["messages"]) == 1
            proposal = archived_args(44)
            [choice] = proposal["selected"]
            assert choice.pop("evaluations") == old_report["references"]
            choice["reports"] = [report["message_id"]]
            # Re-express only the archived proposal shape; the original file is immutable.
            [anchor] = choice["anchors"]
            assert anchor["fault_kind"] == "MISSING" and anchor["expected_spec"]
            _reexpress_archived_locations(proposal)
            _flatten_archived_result(proposal)
            proposal["hypothesis"] = review["target_ref"]
            return [("save_diagnosis", _archived_save_args(proposal))]
        return [WAIT]

    def replay(ctx, payload):
        n = len(wires)
        if n in (17, 18, 28):
            return  # Initial handoff, request and the original handoff re-expressed as a report.
        if n > 18:
            n -= 2
        if n <= len(batches):
            payload["choices"][0]["message"]["tool_calls"] = batches[n - 1]

    await diagnose(
        store,
        monkeypatch,
        respond,
        submitted=wires,
        quotas={BudgetResource(k): v for k, v in json.loads(ledger)["limits"].items()},
        wire_reply=replay,
        case_id=case_id,
        root=initial["capability"],
        question=initial["task"],
        output_spec=json.loads(case_data)["task"]["output_spec"],
        environment=env,
        allow_model_raw_output=True,
        capabilities=CapabilityRegistry(()),
        host_policy=HostPolicy(
            readable_devices=frozenset(names), allowed_operations=frozenset({READ_CLI})
        ),
    )
    assert len(wires) >= 43 and client.index == len(rows)
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        saved = tx.topology(case_id)
        assert len(saved.nodes) == len(saved.edges) == 8
        for op in ops[:8]:
            node = saved.nodes[op["id"]]
            assert node.type == op["type"]
            [support] = node.supports
            assert support.sources == op["sources"]
        events = [e for e in tx.diagnosis_events(case_id) if e.get("name") == "record_topology"]
        assert [e["ordinal"] for e in events] == list(range(16))
        [turn] = {e["turn"] for e in events}
        assert tx.turn(case_id, turn)[1]["tool_calls"] == translated
        for event, op in zip(events, ops, strict=True):
            [row] = event["result"]["_operations"]
            assert row["ok"] and row["changed"]
            if op["op"] == "add_edge":
                edge = saved.edges[row["id"]]
                assert (edge.source, edge.relation, edge.target) == (op["source"], op["relation"], op["target"])
                assert edge.supports[0].sources == op["sources"] and edge.supports[0].basis == op["basis"]
        [message] = formal_reports(tx, case_id)
        assert message["reviews"] == [review]
        assert {ref for b in message["claim_basis"].values() for ref in b["evidence"]} == spans
        assert dict(delivered_messages(tx, case_id, message["receiver"]))[message["message_id"]] == [review["target_ref"]]
        log = tx.diagnosis_events(case_id)
        assert not any(e["kind"] == "independent_evaluation" for e in log)
        [action] = [e for e in log if e.get("name") == "save_diagnosis"]
        assert action["reason_code"] == "CTBENCH_ANSWER_FIELDS", action
