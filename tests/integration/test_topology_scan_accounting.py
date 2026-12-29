"""Count actual archive reads inside topology writes, excluding SDK history projection."""

import json

import pytest
from test_runtime_evaluation import CASE, GDA, RECORD_SAMPLE, WAIT, append_observation, diagnose
from test_structural_assertions_k4 import SCOPING, interface, record_nodes

from anthill.evidence import sources
from anthill.evidence.raw_outputs import RawOutputStore
from anthill.host import executor
from anthill.host.budget import BudgetResource
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore


@pytest.mark.parametrize("correct", [False, True])
@pytest.mark.parametrize("mode, reads, code", [
    ("ok", 2, "UPDATED"), ("limited", 1, "BUDGET_EXHAUSTED"),
    ("mixed", 2, "UPDATED"), ("shared", 1, "UPDATED"),
    ("denied", 1, "SOURCE_UNAVAILABLE"), ("stale", 1, "EVIDENCE_VERSION_MISMATCH"),
    ("write_error", 2, "TOOL_ERROR"), ("publish_type", 2, "TOOL_ERROR"),
])
async def test_scan_cost_survives_rejection(tmp_path, monkeypatch, correct, mode, reads, code):
    store = SQLiteDomainStore(tmp_path / "cost.db")
    scan = BudgetResource.ARCHIVE_SCAN_BYTES
    wires, charges, captures = [], [], []
    update, read = executor.update_topology, RawOutputStore.read_capture
    name = "correct_topology" if correct else "record_topology"

    def count(raw, digest, size, **kwargs):
        data = read(raw, digest, size, **kwargs)
        captures.append(digest)
        return data

    def measured(*args, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(RawOutputStore, "read_capture", count)
            return update(*args, **kwargs)

    monkeypatch.setattr(executor, "update_topology", measured)

    def respond(ctx):
        n = len(wires)
        if n == 1:
            append_observation(store)
            append_observation(store, data=b"sample state closed" if mode == "shared" else b"sample state opened")
            seed = record_nodes(["task:question"], interface("port", properties={"x": 0}),
                                basis="unresolved", note="Unknown")
            return [RECORD_SAMPLE, ("record_evidence", {"observation_id": "O2", "line_ranges": [[1, 1]]}),
                    *([seed] if correct else [])]
        with store.transaction(write=False) as tx:
            charges.append(tx.budget(CASE)[1].used[scan])
        if n == 2:
            if mode == "denied":
                allowed = sources.authorized_stdout
                monkeypatch.setattr(sources, "authorized_stdout",
                                    lambda c, o: o.observation_id != "O2" and allowed(c, o))
            if mode == "stale":
                verify = sources.verify_source

                def stale(tx, case, row, *args, **kwargs):
                    if row.observation_id == "O2":
                        raise sources.ContractViolation("EVIDENCE_VERSION_MISMATCH")
                    return verify(tx, case, row, *args, **kwargs)

                monkeypatch.setattr(sources, "verify_source", stale)
            if mode in {"write_error", "publish_type"}:
                replace = DomainTransaction.replace_topology

                def fail(tx, before, after):
                    replace(tx, before, after)
                    if mode == "publish_type":
                        raise TypeError("private write error")
                    raise RuntimeError("private write error")

                monkeypatch.setattr(DomainTransaction, "replace_topology", fail)
        if n == 2 or (n == 3 and mode == "limited"):
            refs = ["E1", "O2"] if mode == "mixed" else ["E1", "E2"]
            if correct:
                return [(name, {"corrections": [
                    {"action": "replace_property", "node_id": "port", "property": "x", "value": 1,
                     "sources": refs, "basis": "observed"}]})]
            return [record_nodes(refs, interface("new"))]
        if "handoff" in ctx:
            return [("handoff", {"receiver": GDA, "references": []})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, root=SCOPING, submitted=wires,
                   quotas={scan: 57 if mode == "limited" else 1024})
    assert len(captures) == reads
    assert charges[:2] == ([38] if mode in {"denied", "stale"} else [38, 38 + reads * 19])
    if mode == "limited":
        assert charges[2] == 57
    with store.transaction(write=False) as tx:
        actions = [e for e in tx.diagnosis_events(CASE) if e.get("kind") == "action" and e.get("name") == name]
    for index, wire in enumerate(wires[2:4 if mode == "limited" else 3]):
        row = json.loads([m["content"] for m in wire["messages"] if m["role"] == "tool"][-1])
        event = actions[index]
        if code == "BUDGET_EXHAUSTED":
            assert event["outcome"] == "REJECTED" and event["reason_code"] == code
            assert "record_evidence" not in str(row)
        elif code in {"SOURCE_UNAVAILABLE", "EVIDENCE_VERSION_MISMATCH"}:
            assert event["outcome"] == "EXECUTED" and row["status"] == "FAILED"
        elif code == "TOOL_ERROR":
            assert event["outcome"] == "FAILED" and event["reason_code"] == code
        else:
            assert event["outcome"] == "EXECUTED" and row["status"] == code
    with store.transaction(write=False) as tx:
        ledger = tx.budget(CASE)[1]
        assert ledger.used[scan] == (57 if mode == "limited" else 38 + reads * 19)
        assert not ledger.reservations
        nodes = tx.topology(CASE).nodes
        if correct:
            assert nodes["port"].properties["x"][0].value == int(code == "UPDATED")
        else:
            assert ("new" in nodes) == (code == "UPDATED")


@pytest.mark.parametrize("correct", [False, True])
@pytest.mark.parametrize("failure", [ValueError, TypeError, KeyError])
async def test_unknown_apply_error_discards_only_current_delta(tmp_path, monkeypatch, correct, failure, caplog):
    from anthill.topology.pool import TopologyPool

    store = SQLiteDomainStore(tmp_path / "apply.db")
    apply = TopologyPool.apply
    name = "correct_topology" if correct else "record_topology"
    wires, calls = [], []

    def faulty(pool, item, **kwargs):
        calls.append(item)
        if len(calls) == 2:
            raise failure("private invariant")
        return apply(pool, item, **kwargs)

    def respond(ctx):
        if len(wires) == 1:
            append_observation(store)
            return [RECORD_SAMPLE, record_nodes(["task:question"], interface("port", properties={"x": 0, "y": 0}),
                                               basis="unresolved", note="Unknown")]
        if len(wires) == 2:
            monkeypatch.setattr(TopologyPool, "apply", faulty)
            if correct:
                return [("correct_topology", {"corrections": [
                    {"action": "replace_property", "node_id": "port", "property": p, "value": 1,
                     "basis": "observed", "sources": ["E1"]} for p in ("x", "y")]})]
            return [record_nodes(["E1"], interface("a"), interface("b"))]
        if "handoff" in ctx:
            return [("handoff", {"receiver": GDA, "references": []})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires, root=SCOPING)
    row = json.loads([m["content"] for m in wires[2]["messages"] if m["role"] == "tool"][-1])
    with store.transaction(write=False) as tx:
        event = next(e for e in reversed(tx.diagnosis_events(CASE))
                     if e.get("kind") == "action" and e.get("name") == name)
    assert event["feedback"]["status"] == "FAILED"
    assert not any(t in str(row) for t in ("private", "TARGET_UNAVAILABLE", "PARTIAL", "retry"))
    assert "private invariant" in caplog.text and len(calls) == 2
    with store.transaction(write=False) as tx:
        nodes = tx.topology(CASE).nodes
        assert list(nodes) == ["port"] and nodes["port"].properties["x"][0].value == 0
        assert tx.budget(CASE)[1].used[BudgetResource.ARCHIVE_SCAN_BYTES] == 38


@pytest.mark.parametrize("raw", [False, True])
@pytest.mark.parametrize("correct", [False, True])
async def test_source_guidance_matches_menu(tmp_path, monkeypatch, raw, correct):
    wires = []
    name = "correct_topology" if correct else "record_topology"

    def respond(ctx):
        n = len(wires)
        if n == 1:
            seed = record_nodes(["task:question"], interface("port", properties={"x": 0}),
                                basis="unresolved", note="Unknown link")
            return [seed]
        if n in (2, 3):
            args = {"sources": ["E999"], "basis": "observed"} if n == 2 else {
                "sources": ["task:question"], "basis": "unresolved", "note": "Possible link",
            }
            if correct:
                args = {"corrections": [{"action": "replace_property", "node_id": "port",
                                         "property": "x", "value": 1, **args}]}
            else:
                args["nodes"] = [interface("new")]
            return [(name, args)]
        if "handoff" in ctx:
            return [("handoff", {"receiver": GDA, "references": []})]
        return [WAIT]

    store = SQLiteDomainStore(tmp_path / "menu.db")
    await diagnose(store, monkeypatch, respond, root=SCOPING, submitted=wires, allow_model_raw_output=raw)
    menu = {t["function"]["name"]: t["function"] for t in wires[1]["tools"]}
    assert ("record_evidence" in menu) == raw
    row = json.loads([m["content"] for m in wires[2]["messages"] if m["role"] == "tool"][-1])
    assert row["status"] == "FAILED" and row["errors"]
    if not raw:
        assert "record_evidence" not in str(menu)
        assert "unresolved" in str(menu[name]["parameters"])
        assert "current authorized" in row["errors"][0]["message"]
    with store.transaction(write=False) as tx:
        actions = [e for e in tx.diagnosis_events(CASE) if e.get("name") == name and e["kind"] == "action"]
        assert [e["outcome"] for e in actions[-2:]] == ["EXECUTED", "EXECUTED"]
        assert [e["feedback"]["status"] for e in actions[-2:]] == ["FAILED", "UPDATED"]
        assert not tx.spans(CASE)


async def test_ordinary_query_filters_unaffordable_source(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "query.db")
    wires = []

    def respond(ctx):
        if len(wires) == 1:
            append_observation(store)
            return [RECORD_SAMPLE]
        if len(wires) == 2:
            return [record_nodes(["E1"], interface("port"))]
        if len(wires) == 3:
            return [("query_topology", {"purpose": "Check links.", "node": "port"})]
        if "handoff" in ctx:
            return [("handoff", {"receiver": GDA, "references": []})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, root=SCOPING, submitted=wires,
                   quotas={BudgetResource.ARCHIVE_SCAN_BYTES: 38})
    row = json.loads([m["content"] for m in wires[3]["messages"] if m["role"] == "tool"][-1])
    assert row["status"] == "SUCCEEDED" and not row["components"]
    with store.transaction(write=False) as tx:
        assert "port" in tx.topology(CASE).nodes
        assert tx.budget(CASE)[1].used[BudgetResource.ARCHIVE_SCAN_BYTES] == 38
