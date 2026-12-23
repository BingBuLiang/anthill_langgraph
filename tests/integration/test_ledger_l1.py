"""L1 identity, recovery and coverage through the offline Anthill runtime."""

import sqlite3
from functools import partial

import pytest
from test_diagnostic_ledger import actions, item, ledger_rows, scenario, update
from test_feature_recovery import fixture
from test_ledger_c4 import FINISH, checked, workflow
from test_runtime_evaluation import CASE, GDA, WAIT

from anthill.case import ledger
from anthill.case.records import current_epochs
from anthill.context.topology import topology_snapshot
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def target(name, status="PENDING", **edits):
    return dict(scope="TASK", feature=name, status=status, **edits)


def by_id(number, status="PENDING", **edits):
    return dict(item_id=f"I{number}", status=status, **edits)


async def test_task_local_resolution(tmp_path):
    store = SQLiteDomainStore(tmp_path / "task.db")
    root, _, _ = await fixture(store, node=False)
    with store.transaction() as tx:
        tx.add_task(CASE, "T1", ())
        peer = tx.add_instance(CASE, GDA, task_id="T1", fingerprint="peer")
        snapshot = partial(topology_snapshot, epochs=current_epochs(tx, CASE),
                           allow_model_raw_output=True)

        def write(actor, *items):
            return ledger.update_ledger(tx, CASE, actor, ledger.UpdateLedger(items=list(items)),
                                        snapshot=snapshot, material=None)

        assert write(root, target(" A  b ", note="scope"))["entries_changed"] == 1
        assert write(peer, target("B"))["entries_changed"] == 1
        assert write(root, by_id(1, "IRRELEVANT"))["entries_changed"] == 1
        before = tx.changes
        for row in [target("A  b", "IRRELEVANT"), by_id(1, "IRRELEVANT")]:
            assert write(root, row)["entries_changed"] == 0
        for batch in [(target("A  b"), by_id(1)), (target("B"), by_id(2)),
                      (target("B"), target(" B ")), (target("B"), by_id(1, refs=["I1"]))]:
            with pytest.raises(ledger.LedgerRejected) as exc:
                write(root, *batch)
            assert exc.value.detail[0]["field_path"].startswith("items[1].")
        resolve = partial(ledger.resolve_ledger_item, tx, CASE)
        assert resolve(root, "I1").item == "A  b" and resolve(root, "I1").note == "scope"
        assert resolve(peer, "I1").item == "B"
        with pytest.raises(PermissionDenied):
            resolve("unknown", "I1")
        with pytest.raises(PermissionDenied):
            write("unknown", by_id(1))
        for bad in ("I01", "I0", "I2", "T1:I1"):
            with pytest.raises(ContractViolation, match="UNAVAILABLE"):
                resolve(root, bad)
        assert tx.changes == before
    with sqlite3.connect(store.path) as db:
        db.execute("DELETE FROM diagnostic_ledger WHERE task_id='T0'")
    with store.transaction(write=False) as tx:
        with pytest.raises(ContractViolation, match="MISSING"):
            ledger.resolve_ledger_item(tx, CASE, root, "I1")
        assert not tx.ledger_entries(CASE, "T0")


@pytest.mark.parametrize("damage", ["high", "both", "orphan", "receipt", "clean"])
async def test_recovery_before_feature_retry(tmp_path, monkeypatch, damage):
    from test_ca_a_structural_discovery import query, read
    from test_diagnostic_ledger import handoff, topology
    from test_feature_recovery import fail
    from test_ledger_repairs import CONFIG, run_config
    from test_structural_assertions_k4 import SCOPING

    from anthill.host import features, loop, runtime

    store = SQLiteDomainStore(tmp_path / "recover.db")
    run, prepare, retry = runtime.run_case, loop._prepare_turn, loop.retry_features
    scope = iter([topology(), query(), handoff("B")])
    retried = []

    def stop(*args, **kwargs):
        if actions(store):
            raise RuntimeError("before input")
        return prepare(*args, **kwargs)

    def watch(tx, case, authorize, **kwargs):
        retried.append(True)
        return retry(tx, case, authorize, **kwargs)

    async def resume(db, case, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(loop, "_prepare_turn", stop)
            patch.setattr(features, "publish_features", fail)
            with pytest.raises(RuntimeError, match="before input"):
                await run(db, case, **kwargs)
        assert actions(store)[0]["result"]["item_ids"][-1] == "I19"
        with db.transaction(write=False) as tx:
            assert tx.feature_backlog(case) == ({}, {"B"})
        with sqlite3.connect(db.path) as conn:
            if damage == "receipt":
                conn.execute("UPDATE diagnosis_events SET payload=json_set(payload, "
                             "'$.result.item_ids[0]', 'I1') WHERE json_extract(payload, '$.name') "
                             "= 'update_ledger' AND json_extract(payload, '$.ordinal') = 0")
            elif damage != "clean":
                if damage != "orphan":
                    conn.execute("DELETE FROM diagnostic_ledger WHERE seq=19")
                conn.execute("DELETE FROM diagnostic_ledger_identity WHERE seq=19")
                if damage != "high":
                    conn.execute("UPDATE diagnostic_tasks SET ledger_high_water=18")
        monkeypatch.setattr(loop, "retry_features", watch)
        return await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", resume)

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            return [next(scope)]
        if not actions(store, "read_cli"):
            return [read(CONFIG, "B")]
        if not actions(store):
            return [update(*(target(str(i)) for i in range(18))), update(by_id(19)),
                    update(target("failed"), by_id(99))]
        return [WAIT]

    if damage == "clean":
        await run_config(store, monkeypatch, respond)
        assert retried and ledger_rows(store)[-1]["item_id"] == "I20"
        assert len(ledger_rows(store)) == 20
    else:
        with pytest.raises(ContractViolation, match="LEDGER_(IDENTITY|RECEIPT)_INCONSISTENT"):
            await run_config(store, monkeypatch, respond)
        assert not retried and all(r["feature"] != "OSPF" for r in ledger_rows(store))


async def test_wire_ids_and_mixed_rejection(tmp_path, monkeypatch):
    import json

    from test_ledger_c3 import script

    from anthill.host.loop import _recovery_progress

    store = SQLiteDomainStore(tmp_path / "wire.db")
    bodies = []
    invalid = [
        (by_id(2, feature=None), "feature"), (target(None), "feature"),
        (target("x", device=None), "device"), (by_id(2, scope="TASK"), "scope"),
        (by_id(2, note=None), "note"), (by_id(2, refs=None), "refs"),
        (target("x", item_id=None), "item_id"), (dict(item(), scope=None), "scope"),
        (by_id(99), "item_id"), ({"item_id": "I2"}, "status"),
        (by_id(2, task_id="T1"), "task_id"), (target("x", item="y"), "item"),
    ]
    respond = script(
        [update(target("Path", note="first"))],
        [update(by_id(2), item("D", "Path"), item())],
        [update(item(), item(" d ", " Path "), target("Path"))],
        *[[update(item("C", "temp"), bad) for bad, _ in invalid[i:i+4]]
          for i in range(0, len(invalid), 4)],
        [update(by_id(2, "INVESTIGATING", note="", refs=[]))],
    )
    _, wires, _ = await scenario(store, monkeypatch, respond, submitted=bodies)
    first, mixed, repeat, *rest = actions(store)
    assert first["result"]["item_ids"] == ["I2"]
    assert mixed["result"] == {"item_ids": ["I2", "I4", "I1"], "entries_changed": 2,
                               "status": "UPDATED"}
    assert repeat["result"] == {"item_ids": ["I1", "I4", "I2"], "entries_changed": 0,
                                "status": "UNCHANGED"}
    assert not _recovery_progress(repeat)
    for event, (_, field) in zip(rest[:-1], invalid, strict=True):
        assert event["outcome"] == "REJECTED"
        assert event["detail"][0]["field_path"] == f"items[1].{field}"
    assert len(ledger_rows(store)) == 4
    assert ledger_rows(store)[0]["note"] == ""
    sent = [json.loads(m["content"]) for body in bodies for m in body["messages"]
            if m["role"] == "tool"]
    assert any(msg.get("result") == mixed["result"] for msg in sent)
    view = wires[-1]["projection"]["diagnostic_ledger"]
    assert view["TASK"] == [{"item_id": "I2", "feature": "Path", "status": "INVESTIGATING"}]
    assert view["DEVICE"]["D"] == {"item_id": "I3", "status": "PENDING", "features": [
        {"item_id": "I4", "feature": "Path", "status": "PENDING"},
    ]}


@pytest.mark.parametrize("status", ["PENDING", "INVESTIGATING", "UNRESOLVED", "missing"])
async def test_task_blocks_complete_and_repair_by_id(tmp_path, monkeypatch, status):
    store = SQLiteDomainStore(tmp_path / "complete.db")
    goal = target("Path", status, note="Unknown impact") if status != "missing" else target(
        "Path", "INVESTIGATED", refs=["E1"], note="original",
    )

    def attempt(n, ctx):
        if n == 0:
            if status == "missing":
                with sqlite3.connect(store.path) as db:
                    db.execute("DELETE FROM diagnostic_ledger WHERE seq=2")
            return [FINISH]
        if n == 1 and status != "UNRESOLVED":
            [row] = ctx["events"][0]["system"]["open_items"]
            assert row == dict(target("Path", "PENDING" if status == "missing" else status),
                               item_id="I2")
            if status == "missing":
                assert "Restored as PENDING (I2)" in ctx["events"][0]["system"]["guidance"]
                assert ledger_rows(store)[0] == dict(row, device=None, refs=[], note="")
            return [FINISH]
        if n == (1 if status == "UNRESOLVED" else 2):
            [error] = ctx["projection"]["feedback"]
            assert error["reason_code"] == "COVERAGE_INCOMPLETE"
            assert "I2 TASK Path" in error["result"]["errors"][0]["guidance"]
            return [update(by_id(2, "INVESTIGATED", refs=["E1"], note="checked"))]
        return [FINISH]

    result, _, _ = await scenario(store, monkeypatch, workflow(
        attempt, initial=[update(checked(), goal)],
    ))
    assert result.diagnostic_decision == "complete"
    assert actions(store)[-1]["result"]["item_ids"] == ["I2"]


@pytest.mark.parametrize("decision", ["abstain", "partial"])
async def test_task_does_not_gate_other_results(tmp_path, monkeypatch, decision):
    from test_diagnosis_closure import close
    from test_runtime_p2a import ABSTAIN

    store = SQLiteDomainStore(tmp_path / "other.db")
    partial_result = ("save_diagnosis", dict(kind="PARTIAL", summary="B down", sources=["E1"],
                                              unresolved=["Path unknown"]))
    steps = iter([[ABSTAIN if decision == "abstain" else partial_result],
                  [close("R2") if decision == "abstain" else close("R1", "R2")]])
    result, _, _ = await scenario(store, monkeypatch, workflow(
        lambda n, ctx: next(steps), initial=[update(checked(), target("Path"))],
    ))
    assert result.diagnostic_decision == decision
    assert [a["outcome"] for a in actions(store, "finish_diagnosis")] == ["ACCEPTED"]


@pytest.mark.parametrize("failure", ["none", "local", "outer"])
async def test_finish_supplement_commit_boundary(tmp_path, monkeypatch, failure):
    from anthill.communication import tools
    from anthill.host import loop, runtime
    from anthill.infrastructure.storage.sqlite_store import DomainTransaction

    store = SQLiteDomainStore(tmp_path / "supplement.db")
    run, dispatch = runtime.run_case, loop.dispatch
    restore = DomainTransaction.restore_ledger_progress

    # Leave a verified HANDOFF device unseeded until final coverage.
    monkeypatch.setattr(
        tools, "initialize_ledger",
        lambda tx, case, task, *a, **kw: tx.ensure_ledger_devices(case, task, ["B"]),
    )

    def fail_local(tx, case, task):
        restore(tx, case, task)
        assert tx.ledger_entries(case, task)[-1]["item_id"] == "I2"
        raise ContractViolation("supplement failed")

    def fail_outer(*args, **kwargs):
        event = dispatch(*args, **kwargs)
        if isinstance(event, dict) and event["name"] == "finish_diagnosis":
            assert event["reason_code"] == "COVERAGE_REVIEW"
            raise RuntimeError("after savepoint")
        return event

    def unchanged():
        with SQLiteDomainStore(store.path).transaction(write=False) as tx:
            assert len(tx.ledger_identities(CASE, "T0")) == 1
            assert not any(e["kind"] == "coverage_review" for e in tx.diagnosis_events(CASE))
            assert tx._one("SELECT ledger_high_water FROM diagnostic_tasks")[0] == 1

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(loop, "dispatch", fail_outer)
            with pytest.raises(RuntimeError, match="after savepoint"):
                await run(db, case, **kwargs)
        unchanged()
        assert not actions(store, "finish_diagnosis")
        return await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})

    if failure == "outer":
        monkeypatch.setattr(runtime, "run_case", restart)
    if failure == "local":
        monkeypatch.setattr(DomainTransaction, "restore_ledger_progress", fail_local)

    def attempt(n, ctx):
        if n == 0:
            return [FINISH]
        if failure == "local" and n == 1:
            unchanged()
            [error] = ctx["projection"]["feedback"]
            assert "Could not restore D" in str(error) and "I2" not in str(error)
            assert "D" not in ctx["projection"]["diagnostic_ledger"]["DEVICE"]
            monkeypatch.setattr(DomainTransaction, "restore_ledger_progress", restore)
            return [FINISH]
        if n == 1 + (failure == "local"):
            assert ctx["events"][0]["system"]["open_items"] == [
                item("D", scope="DEVICE", item_id="I2")]
            with SQLiteDomainStore(store.path).transaction(write=False) as tx:
                entry = ledger.resolve_ledger_item(tx, CASE, ctx["instance_handle"], "I2")
                assert entry.device == "D" and entry.status == "PENDING"
            return [update(by_id(2, "IRRELEVANT", note="Excluded by scope"))]
        return [FINISH]

    result, _, _ = await scenario(store, monkeypatch, workflow(
        attempt, scope=("B", "D"), initial=[update(checked())],
    ))
    assert result.diagnostic_decision == "complete"


async def test_two_hundred_items_compact_and_correct(tmp_path, monkeypatch):
    import json
    import re

    store = SQLiteDomainStore(tmp_path / "large.db")
    goals = [target(f"path {i}", "INVESTIGATED", note="verified", refs=["E1"])
             for i in range(100)]
    ports = [checked(feature=f"port {i}") for i in range(99)]
    goals[0] = target("path 0", "INVESTIGATING")
    ports[0] = item(feature="port 0", status="UNRESOLVED", note="unknown")
    pressure = 1
    seen = set()

    def count(messages, tools):
        ctx = json.loads(messages[-1]["content"])
        view = ctx["projection"].get("diagnostic_ledger", {})
        if ctx.get("capability") == GDA and view.get("TASK"):
            if pressure and "open_count" not in view:
                return 12000
            if pressure == 2 and len(view["TASK"]) > 1:
                return 9000
        return 100

    def attempt(n, ctx):
        nonlocal pressure
        view = ctx["projection"]["diagnostic_ledger"]
        if n == 0:
            assert len(view["TASK"]) == 100 and view["open_count"] == 2
            assert view["omitted_details"] == {"notes": 99, "refs": 99}
            pressure = 2
            with sqlite3.connect(store.path) as db:
                db.execute("UPDATE diagnostic_ledger SET refs='[]' WHERE seq BETWEEN 3 AND 8")
            return [FINISH]
        if n == 1:
            assert view["omitted_tasks"] == {"INVESTIGATED": 99}
            assert view["DEVICE"]["B"]["omitted_features"] == {"INVESTIGATED": 98}
            assert view["open_count"] == 2 and view["TASK"] == [
                {"item_id": "I2", "feature": "path 0", "status": "INVESTIGATING"}]
            assert ctx["events"][0]["system"]["open_items"][0]["item_id"] == "I2"
            return [FINISH]
        if n in (2, 4):
            [error] = ctx["projection"]["feedback"]
            msg = error["result"]["errors"][0]["guidance"]
            ids = set(re.findall(r"I([0-9]+) (?:TASK|DEVICE)", msg))
            assert not seen.intersection(ids) and "BASIS_REQUIRED" in msg
            if n == 2:
                assert "3 more blocking items omitted" in msg
            seen.update(ids)
            return [update(*(by_id(i, "INVESTIGATED", refs=["E1"], note="verified")
                             for i in sorted(ids)))]
        if n == 3:
            pressure = 0
        if n == 5:
            assert len(view["TASK"]) == 100 and len(ledger_rows(store)) == 200
        return [FINISH]

    result, _, _ = await scenario(
        store, monkeypatch, workflow(attempt, initial=[update(checked(), *goals, *ports)]),
        provider_options={"provider_input_token_count": count},
    )
    assert result.diagnostic_decision == "complete"
    assert seen == {"2", "3", "4", "5", "6", "7", "8", "102"}


async def test_stale_claim_keeps_identity_and_actual_status(tmp_path, monkeypatch):
    from test_ledger_w2 import claim, record, request
    from test_runtime_evaluation import HVA, inconclusive

    store = SQLiteDomainStore(tmp_path / "stale.db")
    pins = []

    def attempt(n, ctx):
        if n == 0:
            return [request("H1", "E1"), WAIT]
        if n == 1:
            return [update(target("private goal", "INVESTIGATED", refs=pins, note="private")),
                    request("H1", "E1"), WAIT]
        if n == 2:
            [goal] = ctx["projection"]["diagnostic_ledger"]["TASK"]
            assert goal["item_id"] == "I2" and goal["unavailable_refs"] == pins
            with store.transaction(write=False) as tx:
                row = ledger.resolve_ledger_item(tx, CASE, ctx["instance_handle"], "I2")
                assert row.status == "INVESTIGATED" and row.refs[0].endswith("@1")
            return [FINISH]
        if n == 3:
            [error] = ctx["projection"]["feedback"]
            msg = error["result"]["errors"][0]["guidance"]
            assert "I2 TASK private goal is INVESTIGATED" in msg and pins[0] in msg
            assert "STALE" in msg and "refs: []" in msg
            return [update(by_id(2, "INVESTIGATING")),
                    update(by_id(2, "INVESTIGATING", refs=[], note="check revised finding"))]
        if n == 4:
            bad, good = actions(store)[-2:]
            assert bad["outcome"] == "REJECTED" and good["result"]["item_ids"] == ["I2"]
            return [update(by_id(2, "INVESTIGATED", refs=["E1"], note="checked"))]
        assert n == 5
        return [FINISH]

    base = workflow(attempt, initial=[update(checked())])

    def respond(ctx):
        if ctx["capability"] == HVA:
            assert "private goal" not in str(ctx)
            if ctx["inbound"] == ["Q2"]:
                if not any(e["name"] == "record_claims" for e in ctx["projection"]["feedback"]):
                    return [record(claim("Alternate path is down."))]
                pins.extend(ctx["projection"]["feedback"][0]["result"]["claims"])
                return [("inform", dict(receiver=GDA, references=pins, note="Review path.")),
                        inconclusive("Q2", "Path unknown."), WAIT]
            if ctx["inbound"] == ["Q3"]:
                return [record(claim("Revised path.", revise=pins[0])),
                        inconclusive("Q3", "Review the revision."), WAIT]
        return base(ctx)

    result, _, _ = await scenario(store, monkeypatch, respond)
    assert result.diagnostic_decision == "complete"


async def test_delivered_evidence_survives_body_eviction(tmp_path):
    from anthill.context.checkpoint import checkpoint
    from anthill.context.projection import model_input
    from anthill.evidence.pool import register_span
    from anthill.host.coverage import complete_coverage
    from anthill.host.history import confirm_delivery
    from tests.archive_fixture import archive_case, capacity_candidate

    store = SQLiteDomainStore(tmp_path / "delivery.db")
    record, call, _, actor, hooks = archive_case(store, CASE)
    data = b"first\nsecond\n"
    row = record(data=data)
    await call(byte_range=[0, len(data)])

    def candidate(tx, keep):
        state = checkpoint(tx, CASE, actor)
        state.update(pending={"E1": "CONTEXT_LIMIT"})
        project = hooks["project"]
        view = project(tx, CASE, actor, tx.history(CASE, actor), events=[], state=state)
        if not keep:
            view = capacity_candidate(tx, CASE, actor, project, view,
                                      [("O1", 0, len(data))], state=state)
        return {"events": [], "projection": view}

    with store.transaction() as tx:
        register_span(tx, CASE, "O1", row.raw_output_refs[0], 6, data[6:])
        register_span(tx, CASE, "O1", row.raw_output_refs[0], 0, data[:6])
        index = candidate(tx, False)
        [entry] = model_input(index)["projection"]["evidence_index"]
        assert entry["consumption"] == "INDEX_ONLY"
        assert confirm_delivery(tx, CASE, actor, "short", index, (),
                                index["projection"]["material_refs"])
    goal = target("Path", "INVESTIGATED", refs=["E1"], note="checked")
    denied = await call("update_ledger", items=[goal])
    assert denied["detail"][0]["code"] == "EVIDENCE_NOT_DELIVERED"
    with store.transaction() as tx:
        full = candidate(tx, True)
        assert confirm_delivery(tx, CASE, actor, "full", full, (),
                                full["projection"]["material_refs"])
        evicted = candidate(tx, False)
        [entry] = model_input(evicted)["projection"]["evidence_index"]
        assert entry["consumption"] == "PREVIOUSLY_DELIVERED"
        assert "E1" not in evicted["projection"]["material_refs"]
    accepted = await call("update_ledger", items=[goal], presented=evicted)
    assert accepted["result"]["item_ids"] == ["I1"]
    with store.transaction() as tx:
        rows, gap = complete_coverage(tx, CASE, actor, tx.instances(CASE),
                                      tx.diagnosis_events(CASE), True)
        assert gap is None and rows[0]["refs"] == ["E1"]


async def test_allocation_interruption_leaves_no_receipt_or_parent(tmp_path, monkeypatch):
    from test_ledger_c3 import script

    from anthill.infrastructure.storage.sqlite_store import DomainTransaction

    store = SQLiteDomainStore(tmp_path / "fault.db")
    allocate = DomainTransaction._ledger_seq

    def interrupt(tx, case, task, scope, device, feature):
        seq = allocate(tx, case, task, scope, device, feature)
        if scope == "TASK":
            assert seq == 3
            raise RuntimeError("before progress")
        return seq

    monkeypatch.setattr(DomainTransaction, "_ledger_seq", interrupt)
    respond = script([update(by_id(1, "INVESTIGATING"), target("goal"), item("D", "port"))])
    _, wires, _ = await scenario(store, monkeypatch, respond)
    [failed] = actions(store)
    assert failed["outcome"] == "FAILED" and "item_ids" not in str(failed)
    assert "I3" not in str(wires[-1]["projection"]["diagnostic_ledger"])
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        assert tx._one("SELECT ledger_high_water FROM diagnostic_tasks")[0] == 1
        assert len(tx.ledger_identities(CASE, "T0")) == 1
        assert tx.ledger_entries(CASE, "T0") == [
            item(scope="DEVICE", item_id="I1", refs=[], note=""),
        ]


async def test_id_does_not_bypass_device_eligibility(tmp_path):
    store = SQLiteDomainStore(tmp_path / "access.db")
    actor, _, _ = await fixture(store, node=False)
    with store.transaction() as tx:
        tx.ensure_ledger_devices(CASE, "T0", ["CE"])
        snapshot = partial(topology_snapshot, epochs=current_epochs(tx, CASE),
                           allow_model_raw_output=True)
        before = tx.changes
        with pytest.raises(ledger.LedgerRejected) as error:
            ledger.update_ledger(tx, CASE, actor, ledger.UpdateLedger(items=[
                target("goal"), by_id(1, "IRRELEVANT", note="Excluded"),
            ]), snapshot=snapshot, material=None)
        assert error.value.code == "DEVICE_OUTSIDE_SCOPE"
        assert error.value.detail[0]["item_id"] == "I1"
        assert tx.changes == before
