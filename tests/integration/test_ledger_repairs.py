# Deprecated: Retained for regression testing.
"""Offline regression cases for gaps between acquisition, delivery and closure."""

import json
import sqlite3
from unittest.mock import patch

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_diagnostic_ledger import CAPTURES, COMMAND, actions, item, rows, update
from test_feature_recovery import create, deliver, fail
from test_ledger_c4 import FINISH, checked, workflow
from test_ledger_w2 import request
from test_ledger_w4 import reviews, snapshot
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, inconclusive
from test_structural_assertions_k4 import SCOPING

from anthill.case.ledger import LedgerEntry
from anthill.contracts.errors import ContractViolation
from anthill.ctbench.session import CTBenchEnvironment
from anthill.entrypoints.application import VerificationCaseApplication
from anthill.evidence import anchors
from anthill.host import executor, features, loop, runtime
from anthill.host.budget import BudgetResource as Budget
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.topology import feature_enrichment
from tests.archive_fixture import archive_case

CONFIG = "display current-configuration"


async def run_config(store, monkeypatch, respond, text="ospf 1\n", **options):
    captures = {**CAPTURES, "B": {**CAPTURES["B"], CONFIG: text}}
    return await run_captures(
        store, monkeypatch, respond, captures, root=SCOPING, question="A cannot reach B via C.",
        **options,
    )


@pytest.mark.parametrize("worker", [SCOPING, HVA])
@pytest.mark.parametrize("parallel", [1, 2])
async def test_finish_between_read_and_input(tmp_path, monkeypatch, worker, parallel):
    store = SQLiteDomainStore(tmp_path / "between.db")
    delivered = []

    def attempt(n, ctx):
        if n == 0:
            return [("inform", {"receiver": worker, "note": "Check the return path at B."})]
        if n == 1:
            with store.transaction(write=False) as tx:
                peer = next(r for r in tx.instances(CASE).values() if r["capability"] == worker)
                assert not tx.relations(CASE)
                assert peer["status"] == "RUNNING" and not peer["turn"]
            return [FINISH]
        feedback = ctx["projection"]["feedback"][0]
        if n == 2:
            assert feedback["reason_code"] == "INVESTIGATION_PENDING"
            assert ctx["events"][0]["system"]["added_features"] == ["OSPF"]
            return [FINISH]
        if n == 3:
            assert feedback["reason_code"] == "COVERAGE_REVIEW"
            assert ctx["events"][0]["system"]["open_items"] == [item(feature="OSPF")]
            return [update(item("B", "OSPF", "UNRESOLVED", note="Return route unknown."))]
        if parallel == 2 and n == 4:
            assert rows(store)[1]["status"] == "UNRESOLVED"
            return [update(checked(feature="OSPF"))]
        if parallel == 2 and n == 5:
            return [FINISH]
        return [WAIT]

    base = workflow(attempt, initial=[update(checked())])

    def respond(ctx):
        if ctx["capability"] == worker and actions(store, "save_diagnosis"):
            if len(actions(store, "read_cli")) == 1:
                return [read(CONFIG, "B")]
            [feedback] = ctx["projection"]["feedback"]
            delivered.append(feedback["result"]["text"])
            return [WAIT]
        return base(ctx)

    result, _, reads = await run_config(
        store, monkeypatch, respond, max_concurrent_model_calls=parallel,
    )
    assert (result.diagnostic_decision == "complete") == (parallel == 2)
    assert reads == [("B", COMMAND), ("B", CONFIG)]
    assert delivered == ["ospf 1\n"]
    assert rows(store)[1]["status"] == ("INVESTIGATED" if parallel == 2 else "UNRESOLVED")
    assert list(map(len, reviews(store))) == [0, 1]
    with store.transaction(write=False) as tx:
        assert tx.saved_result(CASE, "R1")
        action = actions(store, "read_cli")[1]
        origin = [action["turn"], action["ordinal"], "window:O2:0:7"]
        receipts = tx.actor_events(CASE, action["actor"], kinds=("material_delivered",))
        assert any(origin in e.get("origins", ()) and origin[2] in e["raw_spans"]
                   for _, e in receipts)


@pytest.mark.parametrize("parallel", [1, 2])
@pytest.mark.parametrize("pause", ["wait", "report"])
async def test_suspended_reader_resumes_delivery(tmp_path, monkeypatch, parallel, pause):
    store = SQLiteDomainStore(tmp_path / "suspended.db")
    wake = ("inform", {"receiver": HVA, "note": "Review B's configuration."})
    delivered = []

    def attempt(n, ctx):
        if n == 0:
            return [request("H1", "E1"), WAIT] if pause == "report" else [wake]
        if n in (1, 2, 3):
            with store.transaction(write=False) as tx:
                peer = next(r for r in tx.instances(CASE).values() if r["capability"] == HVA)
                assert peer["status"] == "SUSPENDED" and not peer["turn"]
                assert not tx.relations(CASE) and tx.saved_result(CASE, "R1")
                assert tx.feature_backlog(CASE) == ({}, set())
            assert not delivered and rows(store) == [checked()]
            if n > 1:
                [denial] = ctx["projection"]["feedback"]
                assert denial["reason_code"] == "INVESTIGATION_PENDING"
                assert "inform" in denial["guidance"] and "B" in denial["guidance"]
            return [wake] if n == 3 else [FINISH]
        if n == 4:
            assert ctx["events"][0]["system"]["added_features"] == ["OSPF"]
            assert rows(store)[1] == item(feature="OSPF", note="", refs=[])
            return [update(checked(feature="OSPF"))]
        assert n == 5
        return [FINISH]

    base = workflow(attempt, initial=[update(checked())])

    def respond(ctx):
        if ctx["capability"] == HVA and actions(store, "save_diagnosis"):
            if len(actions(store, "read_cli")) == 1:
                end = WAIT if pause == "wait" else inconclusive("Q2", "Return path unknown.")
                return [read(CONFIG, "B"), end]
            feedback = ctx["projection"]["feedback"]
            delivered.append(next(e["result"]["text"] for e in feedback if e["name"] == "read_cli"))
            return [WAIT]
        return base(ctx)

    result, _, reads = await run_config(
        store, monkeypatch, respond, max_concurrent_model_calls=parallel,
    )
    assert result.diagnostic_decision == "complete"
    assert reads == [("B", COMMAND), ("B", CONFIG)] and delivered == ["ospf 1\n"]
    assert reviews(store) == [[], []]
    assert [a.get("reason_code") for a in actions(store, "finish_diagnosis")] == [
        "INVESTIGATION_PENDING", "INVESTIGATION_PENDING", None,
    ]


@pytest.mark.parametrize("mode", ["page", "tail", "cache", "visible", "index", "failed", "other"])
async def test_only_requested_config_feedback_blocks(tmp_path, monkeypatch, mode):
    store = SQLiteDomainStore(tmp_path / "feedback.db")
    tail = "! end\n" if mode == "page" else "ospf 1\n"
    text = "!\n" * 4096 + tail if mode in {"page", "tail"} else "! no features\n"
    quotas = {Budget.NETWORK_READ: 2, Budget.LLM_CALL: 20}
    if mode == "index":
        text *= 20
        quotas[Budget.MODEL_RAW_BYTES] = 64
    if mode == "visible":
        # Older cached actions can carry a receipt without another attached window.
        deliver = executor.deliver_stdout

        def cached(tx, case_id, actor, observation, result, **kwargs):
            if result.get("reused"):
                return dict(result, raw_delivery="ALREADY_VISIBLE")
            return deliver(tx, case_id, actor, observation, result, **kwargs)

        monkeypatch.setattr(executor, "deliver_stdout", cached)
    device = "D" if mode == "other" else "B"
    output = None if mode == "failed" else text
    captures = {**CAPTURES, device: {**CAPTURES[device], CONFIG: output}}
    steps = [read(CONFIG, device)]
    if mode == "page":
        page = {"observation": "O2", "byte_range": [8192, 8192 + len(tail)]}
        steps.append(("read_observation", {**page, "purpose": "Verify output."}))
    if mode in {"cache", "visible"}:
        steps.append(read(CONFIG, device))

    def attempt(n, ctx):
        if n == 0:
            return [("inform", {"receiver": SCOPING, "note": "Check configuration."})]
        return [FINISH] if n <= 3 else [WAIT]

    base = workflow(attempt, initial=[update(checked())])

    def respond(ctx):
        if ctx["capability"] == SCOPING and actions(store, "save_diagnosis"):
            return [steps.pop(0)] if steps else [WAIT]
        return base(ctx)

    result, _, reads = await run_captures(
        store, monkeypatch, respond, captures, root=SCOPING, question="A cannot reach B via C.",
        quotas=quotas,
    )
    feedback = actions(store, "read_cli")[-1]["result"]
    if mode == "index":
        assert feedback["raw_delivery"] == "ARCHIVE_DELIVERY_BUDGET"
    if mode == "cache":
        assert feedback["reused"] and feedback["_redelivered"]
    if mode == "visible":
        assert feedback["raw_delivery"] == "ALREADY_VISIBLE"
    if mode == "failed":
        assert feedback["status"] == "FAILED"
    if mode == "page":
        assert actions(store, "read_observation")[0]["result"]["text"] == tail
    finishes = actions(store, "finish_diagnosis")
    count = {"page": 2, "tail": 1, "cache": 2, "visible": 1}.get(mode, 0)
    assert [a.get("reason_code") for a in finishes[:-1]] == ["INVESTIGATION_PENDING"] * count
    assert finishes[-1]["outcome"] == "ACCEPTED" and result.diagnosis_result
    assert reads == [("B", COMMAND), (device, CONFIG)]


@pytest.mark.parametrize("mode", [
    "normal", "length", "persistent", "restart", "expired", "budget", "terminal",
])
async def test_recover_only_original_delivery(tmp_path, monkeypatch, mode):
    store = SQLiteDomainStore(tmp_path / "truncated.db")
    detect, run = feature_enrichment.detect_features, runtime.run_case
    scans = []
    cut = False

    def flaky(text):
        scans.append(text)
        if len(scans) <= (2 if mode in {"persistent", "restart", "budget"} else 1):
            raise RuntimeError("detector offline")
        return detect(text)

    def wire(ctx, payload):
        nonlocal cut
        if cut:
            payload["choices"][0]["finish_reason"] = (
                "content_filter" if mode == "terminal" else "length"
            )
            cut = False
            if mode == "expired":
                monkeypatch.setattr(loop, "time", lambda: float("inf"))

    def attempt(n, ctx):
        nonlocal cut
        if n == 0:
            return [read(CONFIG, "B")]
        if n == 1:
            cut = mode != "normal"
            return [read(COMMAND, "C")]
        if n == 2:
            return [read(COMMAND, "D")]
        if n == 3:
            return [FINISH]
        return [WAIT]

    async def restart(db, case, **kwargs):
        prepare = loop._prepare_turn

        def interrupt(*args, **options):
            if scans:
                raise RuntimeError("restart after truncation")
            return prepare(*args, **options)

        with monkeypatch.context() as fault:
            fault.setattr(loop, "_prepare_turn", interrupt)
            with pytest.raises(RuntimeError, match="restart after truncation"):
                await run(db, case, **kwargs)
        assert len(scans) == 2
        reopened = SQLiteDomainStore(db.path)
        with reopened.transaction(write=False) as tx:
            assert tx.feature_backlog(case)[0]
        return await run(reopened, case, **kwargs | {"recover": True})

    if mode == "restart":
        monkeypatch.setattr(runtime, "run_case", restart)
    monkeypatch.setattr(feature_enrichment, "detect_features", flaky)
    kwargs = {"quotas": {Budget.LLM_CALL: 12, Budget.NETWORK_READ: 2}} if mode == "budget" else {}
    result, wires, reads = await run_config(
        store, monkeypatch, workflow(attempt, initial=[update(checked())]),
        wire_reply=wire, **kwargs,
    )
    assert scans == ["ospf 1\n"] * {"expired": 1, "terminal": 1, "restart": 3}.get(mode, 2)
    assert reads.count(("B", CONFIG)) == 1
    assert result.diagnosis_result is None
    if mode in {"budget", "expired", "terminal"}:
        assert len(wires) == 12
        assert snapshot(store)["reason"] == {
            "budget": "BUDGET_EXHAUSTED", "expired": "CASE_DEADLINE_REACHED",
            "terminal": "INVALID_MODEL_OUTPUT",
        }[mode]
    with store.transaction(write=False) as tx:
        assert tx.saved_result(CASE, "R1")
        pending, staged = tx.feature_backlog(CASE)
        gaps = mode in {"persistent", "expired", "budget", "terminal"}
        assert bool(pending) == gaps and not staged
        receipts = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "material_delivered"
                    and "window:O2:0:7" in e.get("raw_spans", [])]
        assert receipts
        assert len({e["turn"] for e in receipts}) == len(receipts)
        if mode not in {"normal", "terminal"}:
            assert any(e["kind"] == "model_failure" and e["turn"] == receipts[0]["turn"]
                       and e["finish_reason"] == "length" for e in tx.diagnosis_events(CASE))
        if gaps:
            assert pending[receipts[0]["actor"]] == {tuple(next(
                o for o in receipts[0]["origins"] if o[2] == "window:O2:0:7"
            ))}
        else:
            assert rows(store)[1] == item(feature="OSPF", note="", refs=[])


async def test_truncated_delivery_recovers_via_application(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "application.db")
    start = VerificationCaseApplication.start
    prepare = loop._prepare_turn
    detect = feature_enrichment.detect_features
    cut = False

    def attempt(n, ctx):
        nonlocal cut
        cut = n == 1
        return [read(CONFIG, "B")] if n == 0 else [WAIT]

    def wire(ctx, payload):
        if cut:
            payload["choices"][0]["finish_reason"] = "length"

    async def restart(app, command):
        session = await app._environment.connect()

        def interrupt(*args, **kwargs):
            if scan.called:
                raise RuntimeError("restart before correction")
            return prepare(*args, **kwargs)

        with patch.object(CTBenchEnvironment, "connect", return_value=session), \
                patch.object(feature_enrichment, "detect_features", side_effect=fail) as scan, \
                patch.object(loop, "_prepare_turn", interrupt):
            with pytest.raises(RuntimeError, match="restart before correction"):
                await start(app, command)
            assert scan.call_count == 2
        with store.transaction(write=False) as tx:
            assert tx.feature_backlog(CASE)[0]
            assert any(e.get("finish_reason") == "length" for e in tx.diagnosis_events(CASE))
        # Reconnecting CTBench assigns a new deployment. Only the original snapshot is valid.
        with pytest.raises(ContractViolation, match="RECOVERY_DEPLOYMENT_CHANGED"):
            await app.recover_diagnosis(CASE)
        with patch.object(CTBenchEnvironment, "connect", return_value=session), \
                patch.object(feature_enrichment, "detect_features", wraps=detect) as retry:
            result = await app.recover_diagnosis(CASE)
            retry.assert_called_once_with("ospf 1\n")
            return result

    monkeypatch.setattr(VerificationCaseApplication, "start", restart)
    _, _, reads = await run_config(
        store, monkeypatch, workflow(attempt), wire_reply=wire,
    )
    assert reads == [("B", COMMAND), ("B", CONFIG)]
    with store.transaction(write=False) as tx:
        assert tx.feature_backlog(CASE) == ({}, set())
    assert rows(store)[1] == item(feature="OSPF", refs=[], note="")


async def test_truncated_retry_failure_preserves_committed_delivery(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "retry-fault.db")
    run = runtime.run_case
    lookup = DomainTransaction.pending_feature_snapshot
    cut = False

    def attempt(n, ctx):
        nonlocal cut
        cut = n == 1
        return [read(CONFIG, "B")] if n == 0 else [WAIT]

    def wire(ctx, payload):
        if cut:
            payload["choices"][0]["finish_reason"] = "length"

    def interrupt(tx, case, device):
        if device in tx.feature_backlog(case)[1]:
            raise sqlite3.OperationalError("staged lookup failed")
        return lookup(tx, case, device)

    async def restart(db, case, **kwargs):
        with patch.object(features, "publish_features", fail), \
                patch.object(DomainTransaction, "pending_feature_snapshot", interrupt):
            with pytest.raises(sqlite3.OperationalError, match="staged lookup failed"):
                await run(db, case, **kwargs)
        reopened = SQLiteDomainStore(db.path)
        with reopened.transaction(write=False) as tx:
            assert tx.feature_backlog(case) == ({}, {"B"})
            events = tx.diagnosis_events(case)
            [receipt] = [e for e in events if "window:O2:0:7" in e.get("raw_spans", ())]
            [retry] = [e for e in events if e.get("reason_code") == "OUTPUT_TRUNCATED"]
            assert receipt["turn"] == retry["turn"]
            assert tx.turn(case, retry["turn"])[2]
            used = tx.budget(case)[1].used
        with patch.object(feature_enrichment, "detect_features", side_effect=fail) as scan:
            result = await run(reopened, case, **kwargs | {"recover": True})
            scan.assert_not_called()
        with reopened.transaction(write=False) as tx:
            assert tx.feature_backlog(case) == ({}, set())
            assert tx.budget(case)[1].used[Budget.MODEL_RAW_BYTES] == used[Budget.MODEL_RAW_BYTES]
            assert [e for e in tx.diagnosis_events(case)
                    if e.get("reason_code") == "OUTPUT_TRUNCATED"] == [retry]
        return result

    monkeypatch.setattr(runtime, "run_case", restart)
    _, _, reads = await run_config(store, monkeypatch, workflow(attempt), wire_reply=wire)
    assert reads == [("B", COMMAND), ("B", CONFIG)]
    assert rows(store)[1] == item(feature="OSPF", note="", refs=[])


@pytest.mark.parametrize("mode", ["normal", "restart", "scope", "unknown", "done"])
async def test_orphan_before_projecting_ledger(tmp_path, monkeypatch, mode):
    store = SQLiteDomainStore(tmp_path / "parent.db")
    run = runtime.run_case
    missing = False
    children = [item(feature="NAT", note="", refs=[]), checked(feature="OSPF")]

    def remove_parent():
        with sqlite3.connect(store.path) as db:
            db.execute("DELETE FROM diagnostic_ledger WHERE device='B' AND feature IS NULL")
            if mode == "scope":
                db.execute("UPDATE diagnostic_tasks SET scope='[]'")
            if mode == "unknown":
                db.execute("UPDATE diagnostic_ledger SET device='D'")

    async def resume(db, case, **kwargs):
        if mode == "done":
            await run(db, case, **kwargs)
            remove_parent()
        else:
            prepare = loop._prepare_turn

            def interrupt(*args, **options):
                if missing:
                    raise RuntimeError("restart before projection")
                return prepare(*args, **options)

            with monkeypatch.context() as fault:
                fault.setattr(loop, "_prepare_turn", interrupt)
                with pytest.raises(RuntimeError, match="restart before projection"):
                    await run(db, case, **kwargs)
            with sqlite3.connect(db.path) as conn:
                original, = conn.execute(
                    "SELECT fingerprint FROM instances WHERE capability=?", (GDA,),
                ).fetchone()
                change = "UPDATE instances SET fingerprint=? WHERE capability=?"
                conn.execute(change, ("changed", GDA))
            with pytest.raises(ContractViolation, match="RECOVERY_ROLE_CHANGED"):
                await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})
            assert rows(store) == children
            with sqlite3.connect(db.path) as conn:
                conn.execute(change, (original, GDA))
            # Interrupt once more after the repaired view is delivered, before finish commits.
            with monkeypatch.context() as fault:
                fault.setattr(loop, "dispatch", fail)
                with pytest.raises(RuntimeError, match="injected failure"):
                    await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})
            assert rows(store) == [item(note="", refs=[]), *children]
        return await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})

    if mode in {"restart", "done"}:
        monkeypatch.setattr(runtime, "run_case", resume)

    def attempt(n, ctx):
        nonlocal missing
        if mode == "done":
            return [WAIT]
        if n == 0:
            remove_parent()
            missing = True
            return [read(COMMAND, "D")]
        assert mode in {"normal", "restart"}
        ledger = next(row for row in ctx["projection"]["diagnostic_ledger"]
                      if row["device"] == "B")
        assert ledger["status"] == "PENDING"
        assert rows(store) == [item(note="", refs=[]), *children]
        if n == 1:
            return [FINISH]
        if n == 2:
            assert ctx["projection"]["feedback"][0]["reason_code"] == "COVERAGE_REVIEW"
        return [WAIT]

    initial = [update(checked(), item(feature="NAT"), checked(feature="OSPF"))]
    result, _, _ = await run_config(store, monkeypatch, workflow(attempt, initial=initial))
    assert result.diagnosis_result is None
    if mode in {"scope", "unknown"}:
        with store.transaction(write=False) as tx:
            assert any(e.get("reason_code") == "LEDGER_SCOPE_UNVERIFIED"
                       for e in tx.diagnosis_events(CASE))
    expected = [dict(r, device="D") for r in children] if mode == "unknown" else children
    if mode in {"normal", "restart"}:
        expected = [item(note="", refs=[]), *children]
        assert len(actions(store, "finish_diagnosis")) == 1
    assert rows(store) == expected


async def test_folded_review_then_expired_basis(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "folded.db")
    fresh = anchors.observation_fresh

    def count(messages, tools):
        ctx = json.loads(messages[-1]["content"])
        if ctx.get("capability") == GDA:
            device = next(row for row in ctx["projection"]["diagnostic_ledger"]
                          if row["device"] == "B")
            if device.get("refs") or any(
                f["status"] == "INVESTIGATED" for f in device.get("features", ())
            ):
                return 9000
        return 100

    def attempt(n, ctx):
        device = next(row for row in ctx["projection"]["diagnostic_ledger"]
                      if row["device"] == "B")
        assert "refs" not in device
        assert all(f["status"] != "INVESTIGATED" for f in device.get("features", ()))
        if n == 0:
            return [read(COMMAND, "D")]
        if n == 1:
            return [("record_evidence", {"observation_id": "O2", "line_ranges": [[1, 1]]})]
        if n == 2:
            return [update(item(feature="NAT"), dict(checked(feature="Peer"), refs=["E2"]))]
        if n == 4:
            review = ctx["events"][0]["system"]
            assert review["open_items"] == [item(feature="NAT")]
            assert device["features"] == [{"feature": "NAT", "status": "PENDING"}]
            return [update(checked(feature="NAT"))]
        if n == 5:
            assert all(row["status"] == "INVESTIGATED" for row in rows(store))
            monkeypatch.setattr(anchors, "observation_fresh",
                                lambda obs, now: obs.device != "D" and fresh(obs, now))
        if n == 6:
            [error] = ctx["projection"]["feedback"]
            assert error["reason_code"] == "COVERAGE_INCOMPLETE"
            guidance = error["result"]["errors"][0]["guidance"]
            assert "B / Peer" in guidance and "E2" in guidance
            return [update(item("B", "Peer", "INVESTIGATING", refs=[]))]
        if n == 7:
            assert rows(store)[-1]["refs"] == []
            return [update(checked(feature="Peer"))]
        assert n in (3, 5, 8)
        return [FINISH]

    result, _, _ = await run_config(
        store, monkeypatch, workflow(attempt, initial=[update(checked())]),
        provider_options={"provider_input_token_count": count},
    )
    assert result.diagnostic_decision == "complete"
    assert list(map(len, reviews(store))) == [0, 1]


async def test_last_peer_input_before_budget_exhaustion(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "last.db")

    def attempt(n, ctx):
        if n == 0:
            return [("inform", {"receiver": SCOPING, "note": "Check return path."})]
        return [FINISH]

    base = workflow(attempt, initial=[update(checked())])

    def respond(ctx):
        if ctx["capability"] == SCOPING and actions(store, "save_diagnosis"):
            return [read(CONFIG, "B")] if len(actions(store, "read_cli")) == 1 else [WAIT]
        return base(ctx)

    result, wires, reads = await run_config(
        store, monkeypatch, respond, quotas={Budget.NETWORK_READ: 2, Budget.LLM_CALL: 14},
    )
    assert len(wires) == 14 and reads == [("B", COMMAND), ("B", CONFIG)]
    assert result.diagnosis_result is None
    [denial] = actions(store, "finish_diagnosis")
    assert denial["reason_code"] == "INVESTIGATION_PENDING"
    assert snapshot(store)["reason"] == "BUDGET_EXHAUSTED"
    assert snapshot(store)["tasks"]["T0"] == [checked(), item(feature="OSPF", refs=[], note="")]
    with store.transaction(write=False) as tx:
        assert tx.saved_result(CASE, "R1")


def other_task(tx, device):
    tx.add_task(CASE, "T1", ())
    actor = tx.add_instance(CASE, GDA, task_id="T1", fingerprint="fixture")
    tx.change_status(CASE, actor, "RUNNING", "SUSPENDED")
    tx.ensure_ledger_devices(CASE, "T1", [device])
    return actor


def peer_delivery(tx, peer, action):
    action = dict(action, actor=peer, turn="peer-read", ordinal=0)
    tx.record(CASE, **action)
    return deliver(tx, peer, [action], "peer-input")[0]


@pytest.mark.parametrize("mode", [
    "peer_first", "root_first", "peer_only", "outside", "legacy", "unrelated", "non_config",
])
async def test_staged_feature_blocks_only_affected_scope(tmp_path, monkeypatch, mode):
    store = SQLiteDomainStore(tmp_path / "scope.db")
    device = "D" if mode == "outside" else "B"
    captures = {**CAPTURES, device: {**CAPTURES[device], CONFIG: "ospf 1\n"}}
    if mode != "unrelated":
        monkeypatch.setattr(features, "publish_features", fail)

    def attempt(n, ctx):
        if n == 0:
            return [read(CONFIG, device)]
        if n == 1:
            last = actions(store, "read_cli")[-1]
            with store.transaction() as tx:
                peer = other_task(tx, device)
                if mode in {"legacy", "non_config"}:
                    tx.record(CASE, kind="pending_features", device=device,
                              features={"OSPF": ["O1" if mode == "non_config" else "O2", "T1"]})
                elif mode not in {"root_first", "unrelated"}:
                    peer_delivery(tx, peer, last)
            return [read(COMMAND, "C")]
        if n == 2:
            if mode in {"root_first", "unrelated"}:
                if mode == "unrelated":
                    assert ctx["events"][0]["system"]["added_features"] == ["OSPF"]
                    monkeypatch.setattr(features, "publish_features", fail)
                last = actions(store, "read_cli")[1]
                with store.transaction() as tx:
                    peer = next(a for a, r in tx.instances(CASE).items() if r["task_id"] == "T1")
                    peer_delivery(tx, peer, last)
            return [FINISH]
        return [WAIT]

    # Withhold O2 before dispatch. Dropping receipts after a successful SDK
    # submission would leave an inconsistent input journal on the next turn.
    withhold = mode in {"peer_only", "legacy", "non_config"}

    def count(messages, tools):
        view = json.loads(messages[-1]["content"])["projection"]
        return 8192 if withhold and any(
            pin.startswith("window:O2:") for pin in view["material_refs"]
        ) else 100

    result, _, reads = await run_captures(
        store, monkeypatch, workflow(attempt, initial=[update(checked(), checked(feature="OSPF"))]),
        captures, root=SCOPING, question="A cannot reach B via C.",
        provider_options={"provider_input_token_count": count},
    )
    [finish] = actions(store, "finish_diagnosis")
    if mode in {"outside", "unrelated", "non_config"}:
        assert finish["outcome"] == "ACCEPTED" and result.diagnostic_decision == "complete"
    else:
        assert finish["reason_code"] == "COVERAGE_INCOMPLETE"
        assert "synchronized" in finish["guidance"] and result.diagnosis_result is None
    assert reads.count((device, CONFIG)) == 1
    with store.transaction(write=False) as tx:
        assert tx.pending_features(CASE, device)["OSPF"][1] == (
            "T0" if mode == "root_first" else "T1"
        )
        hits = tx.pending_feature_snapshot(CASE, device)[1].get("OSPF", [])
        assert [hit["task_id"] for hit in hits] == {
            "peer_first": ["T1", "T0"], "root_first": ["T0", "T1"], "peer_only": ["T1"],
            "legacy": [], "non_config": [], "outside": ["T1", "T0"], "unrelated": ["T1"],
        }[mode]
        assert tx.saved_result(CASE, "R1")


@pytest.mark.parametrize("which", ["same", "different", "miss", "both_missing"])
async def test_pending_origins_survive_publication_faults(tmp_path, which):
    store = SQLiteDomainStore(tmp_path / "origins.db")
    record, call, _, root, hooks = archive_case(store, CASE)
    for oid in ["O1", "O2"]:
        row = record(oid, b"ospf 1\n! no hit\n", committed=False)
        row.payload["command_family"] = "running_config_daemon"
        with store.transaction() as tx:
            tx.append_observation(row)
    first = await call(lines=[1, 1])
    line = 2 if which == "miss" else 1
    second = await call(observation="O2" if which == "different" else "O1", lines=[line, line])
    closed = item("CE", "OSPF", "IRRELEVANT", refs=[], note="Only VLAN tagging in scope.")
    pending = [item("CE", "OSPF", note="", refs=[])]
    initial = [] if which == "both_missing" else [closed]
    with store.transaction() as tx:
        peer = other_task(tx, "CE")
        tx.ensure_ledger_devices(CASE, "T0", ["CE"])
        if initial:
            tx.upsert_ledger(CASE, "T0", [LedgerEntry.model_validate(closed)])
        one = peer_delivery(tx, peer, first)
        two, = deliver(tx, root, [second])
        deliver(tx, root, [second], "duplicate")
        # Both enrolled ledgers receive the authorized name before topology publication.
        assert tx.ledger_entries(CASE, "T0")[1:] == (initial or pending)
        assert tx.ledger_entries(CASE, "T1")[1:] == pending
        with patch.object(features, "publish_features", fail):
            assert create(tx, root)["status"] == "UPDATED"
        budget = tx.budget(CASE)[1].used
        deliveries = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "material_delivered"]
    expected = [{"task_id": "T1", "actor": peer, "origin": list(one)}]
    if which != "miss":
        expected.append({"task_id": "T0", "actor": root, "origin": list(two)})
    for method in ("replace_topology", "ensure_ledger_features", "enqueue"):
        with SQLiteDomainStore(store.path).transaction() as tx:
            with patch.object(DomainTransaction, method, side_effect=fail) as fault:
                features.retry_features(tx, CASE, hooks["authorize"])
                assert fault.called
            assert "observed_features" not in tx.topology(CASE).nodes["CE"].properties
            assert tx.pending_features(CASE, "CE") == {"OSPF": ["O1", "T1"]}
            assert tx.pending_feature_snapshot(CASE, "CE")[1] == {"OSPF": expected}
            assert tx.ledger_entries(CASE, "T0")[1:] == (initial or pending)
            assert tx.ledger_entries(CASE, "T1")[1:] == pending
            assert not tx.pending(CASE, peer) and not tx.pending(CASE, root)
    with SQLiteDomainStore(store.path).transaction() as tx:
        with patch.object(feature_enrichment, "detect_features", side_effect=fail) as scan:
            for _ in range(2):
                features.retry_features(tx, CASE, hooks["authorize"])
            scan.assert_not_called()
        assert tx.feature_backlog(CASE) == ({}, set())
        assert tx.pending_feature_snapshot(CASE, "CE") == ({}, {})
        [fact] = tx.topology(CASE).nodes["CE"].properties["observed_features"]
        assert fact.value == "OSPF" and fact.sources == ["O1"]
        assert tx.ledger_entries(CASE, "T0")[1:] == (initial or pending)
        assert tx.ledger_entries(CASE, "T1")[1:] == pending
        assert tx.budget(CASE)[1].used == budget
        assert deliveries == [
            e for e in tx.diagnosis_events(CASE) if e["kind"] == "material_delivered"
        ]
        if which == "miss":
            deliver(tx, root, [first], "later-hit")
        assert [e["added_features"] for _, e in tx.pending(CASE, peer)] == [["OSPF"]]
        notices = [e["added_features"] for _, e in tx.pending(CASE, root)]
        assert notices == ([["OSPF"]] if initial else [])


async def test_mixed_delivery_failed_recovery_then_pending_publish(tmp_path):
    store = SQLiteDomainStore(tmp_path / "mixed.db")
    record, call, _, root, hooks = archive_case(store, CASE)
    raw = b"ospf 1\n! no hit\nrouter bgp 1\nnat outbound 1\n"
    row = record(data=raw, committed=False)
    row.payload["command_family"] = "running_config_daemon"
    with store.transaction() as tx:
        tx.append_observation(row)
        create(tx, root)
        tx.ensure_ledger_devices(CASE, "T0", ["CE"])
    batch = [await call(lines=[i, i]) for i in range(1, 5)]
    detect = feature_enrichment.detect_features
    scans = []

    def flaky(text):
        scans.append(text)
        if text.startswith("nat") or ("bgp" in text and scans.count(text) == 1):
            fail()
        return detect(text)

    with patch.object(feature_enrichment, "detect_features", flaky):
        with store.transaction() as tx:
            _, _, bgp, nat = deliver(tx, root, batch)
            assert tx.feature_backlog(CASE) == ({root: {bgp, nat}}, set())
            assert tx.ledger_entries(CASE, "T0")[1]["feature"] == "OSPF"
            budget = tx.budget(CASE)[1].used
        with SQLiteDomainStore(store.path).transaction() as tx:
            with patch.object(features, "publish_features", fail):
                features.retry_features(tx, CASE, hooks["authorize"])
            assert tx.feature_backlog(CASE) == ({root: {nat}}, {"CE"})
            assert tx.pending_feature_snapshot(CASE, "CE")[1] == {
                "BGP": [{"actor": root, "task_id": "T0", "origin": list(bgp)}],
            }
    expected = [*raw.decode().splitlines(True), "router bgp 1\n", "nat outbound 1\n"]
    assert sorted(scans) == sorted(expected)
    with SQLiteDomainStore(store.path).transaction() as tx:
        with patch.object(feature_enrichment, "detect_features", wraps=detect) as scan:
            features.retry_features(tx, CASE, hooks["authorize"])
            features.retry_features(tx, CASE, hooks["authorize"])
            scan.assert_called_once_with("nat outbound 1\n")
        assert tx.feature_backlog(CASE) == ({}, set())
        assert tx.budget(CASE)[1].used == budget
        assert len(list(tx.actor_events(CASE, root, kinds=("material_delivered",)))) == 1
        assert [e["added_features"] for _, e in tx.pending(CASE, root)] == [
            ["OSPF"], ["BGP", "NAT"],
        ]
        assert [r["feature"] for r in tx.ledger_entries(CASE, "T0")] == [None, "BGP", "NAT", "OSPF"]
