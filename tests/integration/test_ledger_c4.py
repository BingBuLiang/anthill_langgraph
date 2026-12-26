"""Full closure at the Host action boundary using real saved Results and SDK receipts."""

import asyncio
import sqlite3
from collections import Counter

import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_diagnosis_closure import close
from test_diagnostic_ledger import (
    CAPTURES,
    COMMAND,
    actions,
    handoff,
    item,
    rows,
    scenario,
    topology,
    update,
)
from test_ledger_w2 import claim, request, save
from test_runtime_evaluation import CASE, GDA, HVA, RECORD_SAMPLE, WAIT, inconclusive, stored_pin
from test_runtime_p2a import ABSTAIN
from test_structural_assertions_k4 import SCOPING

from anthill.evidence import anchors
from anthill.host import dispatch, features, loop
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.topology import feature_enrichment

FINISH = ("finish_diagnosis", {"results": ["R1"]})


def checked(device="B", feature=None):
    return item(device, feature, "INVESTIGATED", refs=["E1"], note="B interface down.")


def workflow(after_save, *, scope=("B",), initial=()):
    turns = Counter()

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        feedback = ctx["projection"]["feedback"]
        if role == SCOPING:
            if not scope:
                return [handoff()]
            return {1: [topology()], 2: [query()], 3: [handoff(*scope)]}[n]
        if role == HVA:
            if n == 1:
                return [("update_claim", {"claims": [claim("B is down.")]})]
            if not ctx["inbound"]:
                return [WAIT]
            [rid] = ctx["inbound"]
            if rid == "Q2":
                return [("inform", dict(receiver=GDA, note="Check a new peer.")),
                        inconclusive(rid, "Peer still unknown."), WAIT]
            return [("report", dict(request_id=rid, coverage="FULL_MECHANISM",
                                    verdict="SUPPORTED", references=["C1"],
                                    reason="B cannot forward traffic.")), WAIT]
        assert role == GDA
        if n == 1:
            return [read(COMMAND, "B")]
        if n == 2:
            return [RECORD_SAMPLE]
        if n == 3:
            return [("update_hypothesis", {"hypotheses": [{"mechanism": "B cannot forward.",
                                                               "fault_targets": ["B"], "sources": ["E1"]}]}), *initial]
        if n == 4:
            return [request("H1", "E1"), WAIT]
        if n == 5:
            report = next(e["message"] for e in ctx["events"] if "message" in e)
            return [save(report["hypothesis"], report["message_id"])]
        if n == 6:
            assert feedback[0]["result"] == "R1", feedback
        return after_save(n - 6, ctx)

    return respond


@pytest.mark.parametrize("status", ["PENDING", "INVESTIGATING", "UNRESOLVED"])
async def test_complete_always_rechecks(tmp_path, monkeypatch, status):
    store = SQLiteDomainStore(tmp_path / "review.db")
    initial = [update(checked(), item("B", "NAT", status, note="Return path unknown."))]

    def attempt(n, ctx):
        if n in (1, 2):
            [denial] = ctx["projection"]["feedback"]
            assert denial["reason_code"] == ("COVERAGE_REVIEW" if n == 1 else "COVERAGE_INCOMPLETE")
            if n == 2:
                assert "NAT" in denial["result"]["errors"][0]["guidance"]
        return {0: [FINISH], 1: [FINISH], 2: [update(checked(feature="NAT"))], 3: [FINISH]}[n]

    result, _, _ = await scenario(store, monkeypatch, workflow(attempt, initial=initial),
                                  inbox_capacity=1)
    assert result.diagnostic_decision == "complete"
    if status == "UNRESOLVED":
        assert [e["outcome"] for e in actions(store, "finish_diagnosis")] == ["ACCEPTED"]
        assert rows(store) == [checked(), item("B", "NAT", status, refs=[],
                                               note="Return path unknown.")]
    else:
        assert [e["outcome"] for e in actions(store, "finish_diagnosis")] == [
            "REJECTED", "REJECTED", "ACCEPTED",
        ]
    with store.transaction(write=False) as tx:
        assert sum(e["kind"] == "coverage_review" for e in tx.diagnosis_events(CASE)) == (
            0 if status == "UNRESOLVED" else 1
        )


async def test_whole_turn_checked_in_both_orders(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "mixed.db")

    def attempt(n, ctx):
        if n == 1:
            assert rows(store)[0]["status"] == "INVESTIGATING"
        return {
            0: [FINISH, update(item(status="INVESTIGATING"))],
            1: [update(checked()), FINISH],
            2: [update(item(status="UNRESOLVED")), FINISH],
            3: [read(COMMAND, "D"), FINISH],
            4: [FINISH],
        }[n]

    result, _, reads = await scenario(
        store, monkeypatch, workflow(attempt, initial=[update(checked())]),
    )
    assert result.diagnostic_decision == "complete"
    assert reads == [("B", COMMAND), ("D", COMMAND)]
    assert [e.get("reason_code") for e in actions(store, "finish_diagnosis")] == [
        "FINISH_SEPARATE_TURN_REQUIRED",
    ] * 4 + [None]
    assert [e["outcome"] for e in actions(store)] == ["EXECUTED"] * 4
    assert [e["feedback"]["status"] for e in actions(store)] == ["UPDATED"] * 3 + ["FAILED"]
    assert len(rows(store)) == 1


@pytest.mark.parametrize("decision", ["partial", "abstain"])
async def test_switch_after_review(tmp_path, monkeypatch, decision):
    store = SQLiteDomainStore(tmp_path / "switch.db")
    partial = ("save_diagnosis", dict(kind="PARTIAL", summary="B is down.", sources=["E1"],
                                      unresolved=["Return path unknown."]))
    fallback = close("R1", "R2") if decision == "partial" else close("R2")

    def attempt(n, ctx):
        return {0: [FINISH], 1: [FINISH], 2: [partial if decision == "partial" else ABSTAIN],
                3: [fallback, WAIT]}[n]

    result, _, _ = await scenario(store, monkeypatch, workflow(attempt))
    assert result.diagnostic_decision == decision
    assert rows(store) == [item(note="", refs=[])]
    assert [e.get("reason_code") for e in actions(store, "finish_diagnosis")] == [
        "COVERAGE_REVIEW", "COVERAGE_INCOMPLETE", None,
    ]


async def test_restore_missing_scope_and_ignore_failed_updates(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "missing.db")
    initial = [update(checked(), checked("D", "Route")), update(item("E"), item("X"))]

    def attempt(n, ctx):
        if n == 0:
            # The accepted interface belonged to C, even if the current owner changed.
            with sqlite3.connect(store.path) as db:
                db.execute("UPDATE topology_nodes SET payload=json_set(payload, "
                           "'$.properties.device[0].value', 'E') WHERE node_id='port'")
                db.execute("DELETE FROM diagnostic_ledger WHERE device <> 'B'")
            return [FINISH]
        if n == 1:
            assert rows(store) == [
                item("A", note="", refs=[]), checked(),
                item("C", note="", refs=[]), item("D", note="", refs=[]),
            ]
            assert ctx["events"][0]["system"]["open_items"] == [item(d) for d in "ACD"]
            return [update(*(checked(d) for d in "ACD"))]
        assert n == 2
        return [FINISH]

    result, _, _ = await scenario(
        store, monkeypatch, workflow(attempt, scope=("e1", "port"), initial=initial),
    )
    assert result.diagnostic_decision == "complete"
    assert actions(store)[1]["outcome"] == "EXECUTED"
    assert actions(store)[1]["feedback"]["status"] == "FAILED"


@pytest.mark.parametrize("damage", ["note", "refs", "hypothesis", "mixed", "scope"])
async def test_saved_result_does_not_authorize_bad_ledger(tmp_path, monkeypatch, damage):
    store = SQLiteDomainStore(tmp_path / "basis.db")

    def attempt(n, ctx):
        if n == 0:
            with sqlite3.connect(store.path) as db:
                if damage == "scope":
                    db.execute("UPDATE diagnostic_tasks SET scope='[]'")
                elif damage == "note":
                    db.execute("UPDATE diagnostic_ledger SET note=' ' WHERE feature='Peer'")
                else:
                    pin = stored_pin(store, actions(store, "update_hypothesis")[0]["feedback"]["hypotheses"][0]["ref"])
                    refs = {"refs": "[]", "hypothesis": f'["{pin}"]',
                            "mixed": '["E1","E999"]'}[damage]
                    db.execute("UPDATE diagnostic_ledger SET refs=? WHERE feature='Peer'", (refs,))
            return [FINISH]
        if n == 1:
            [denial] = ctx["projection"]["feedback"]
            assert denial["reason_code"] == "COVERAGE_INCOMPLETE"
            message = denial["result"]["errors"][0]["guidance"]
            if damage == "scope":
                assert "scope" in message
                return [ABSTAIN]
            assert "B / Peer" in message
            if damage == "hypothesis":
                assert "Hypothesis alone" in message
            if damage == "mixed":
                assert "E999" in message
            return [update(checked(feature="Peer"))]
        assert n == 2
        return [close("R2") if damage == "scope" else FINISH]

    initial = [update(checked(), checked(feature="Peer"))]
    result, _, _ = await scenario(store, monkeypatch, workflow(attempt, initial=initial))
    assert result.diagnostic_decision == ("abstain" if damage == "scope" else "complete")
    with store.transaction(write=False) as tx:
        assert tx.saved_result(CASE, "R1")
        assert not any(e["kind"] == "coverage_review" for e in tx.diagnosis_events(CASE))


async def test_timeout_during_coverage(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "deadline.db")
    original = dispatch.complete_coverage

    def expire(*args):
        result = original(*args)
        monkeypatch.setattr(dispatch, "time", lambda: float("inf"))
        return result

    monkeypatch.setattr(dispatch, "complete_coverage", expire)
    result, _, _ = await scenario(
        store, monkeypatch, workflow(lambda n, ctx: [FINISH], initial=[update(checked())]),
    )
    assert result.diagnosis_result is None
    assert actions(store, "finish_diagnosis")[0]["reason_code"] == "DEADLINE_REACHED"
    assert result.termination and result.termination["reason_code"] == "CASE_DEADLINE_REACHED"


@pytest.mark.parametrize("mode", ["open", "cancelled", "arrival"])
async def test_overlap_at_finish(tmp_path, monkeypatch, mode):
    store = SQLiteDomainStore(tmp_path / "race.db")
    infer, commit = loop._infer, loop._commit_actions
    returned, released = asyncio.Event(), asyncio.Event()
    received = []

    async def interleave(prepared, *args):
        outcome = await infer(prepared, *args)
        if "Q2" in prepared.context["inbound"]:
            returned.set()
            if mode != "arrival":
                await released.wait()
            else:
                await finishing.wait()
        if prepared.context["capability"] == GDA and finishing.is_set():
            await returned.wait()
            if mode == "arrival" or released.is_set():
                await reported.wait()
        return outcome

    finishing, reported = asyncio.Event(), asyncio.Event()

    async def after(*args, **kwargs):
        await commit(*args, **kwargs)
        if args[3]["capability"] == HVA and returned.is_set():
            reported.set()
        if actions(store, "finish_diagnosis"):
            released.set()

    monkeypatch.setattr(loop, "_infer", interleave)
    monkeypatch.setattr(loop, "_commit_actions", after)

    def attempt(n, ctx):
        if n == 0:
            return [request("H1", "E1")]
        if n == 1 and mode == "cancelled":
            return [("cancel_request", {"request_id": "Q2"})]
        finishing.set()
        received.extend(e["message"]["primitive"] for e in ctx["events"] if "message" in e)
        assert n < 8
        return [FINISH]

    async with asyncio.timeout(12):
        result, _, _ = await scenario(
            store, monkeypatch, workflow(attempt, initial=[update(checked())]),
            max_concurrent_model_calls=2, inbox_capacity=1,
        )
    assert result.diagnostic_decision == "complete"
    *denials, success = actions(store, "finish_diagnosis")
    assert success["outcome"] == "ACCEPTED" and denials
    assert all(e["reason_code"] == "INVESTIGATION_PENDING" for e in denials)
    if mode == "arrival":
        assert "INFORM" in denials[0]["guidance"]
        assert "Q2" in denials[1]["guidance"]
    elif mode == "cancelled":
        assert "progress" in denials[0]["guidance"]
        assert actions(store, "report")[-1]["reason_code"] == "REQUEST_CLOSED"
    else:
        assert "still open" in denials[0]["guidance"]
    assert received == (["INFORM"] if mode == "cancelled" else ["INFORM", "REPORT"])


async def test_mixed_finish_waits_for_partial_refutation_of_selected_fault(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "partial-refutation.db")
    partial = ("save_diagnosis", dict(kind="PARTIAL", summary="B is down.", sources=["E1"],
                                      unresolved=["Return path unknown."]))

    def attempt(n, ctx):
        if n == 0:
            return [partial, request("H1", "E1"), WAIT]
        [message] = [e["message"] for e in ctx["events"] if "message" in e]
        if n == 1:
            assert message["primitive"] == "INFORM"
        else:
            assert n == 2
            assert ctx["projection"]["feedback"][0]["reason_code"] == "INVESTIGATION_PENDING"
            assert (message["coverage"], message["verdict"]) == ("PARTIAL", "REFUTED")
            assert message["reason"] == "Only the backup path was excluded."
        return [close("R1", "R2")]

    respond = workflow(attempt, initial=[update(checked())])

    def review(ctx):
        if ctx["capability"] == HVA and "Q2" in ctx["inbound"]:
            return [("inform", dict(receiver=GDA, note="Backup path checked.")),
                    ("report", dict(request_id="Q2", coverage="PARTIAL", verdict="REFUTED",
                                    references=["C1"], reason="Only the backup path was excluded.")),
                    WAIT]
        return respond(ctx)

    result, _, _ = await scenario(store, monkeypatch, review, inbox_capacity=1)
    assert result.diagnostic_decision == "partial"
    assert [row.result_id for row in result.diagnosis_result.results] == ["R1", "R2"]
    assert [e["outcome"] for e in actions(store, "finish_diagnosis")] == ["REJECTED", "ACCEPTED"]


async def test_new_feature_confirmation_and_lost_row(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "feature.db")
    config = "display current-configuration"
    captures = {**CAPTURES, "B": {**CAPTURES["B"], config: "ospf 1\n"}}

    def attempt(n, ctx):
        if n == 0:
            return [read(config, "B")]
        if n == 1:
            assert not ctx["events"]
            return [FINISH]
        if n == 2:
            assert ctx["events"][0]["system"]["added_features"] == ["OSPF"]
            assert rows(store) == [checked(), checked(feature="OSPF")]
            with sqlite3.connect(store.path) as db:
                db.execute("DELETE FROM diagnostic_ledger WHERE feature='OSPF'")
            return [FINISH]
        if n == 3:
            assert rows(store) == [checked(), item("B", "OSPF", note="", refs=[])]
            return [update(checked(feature="OSPF"))]
        assert n == 4
        return [FINISH]

    initial = [update(checked(), checked(feature="OSPF"))]
    result, _, reads = await run_captures(
        store, monkeypatch, workflow(attempt, initial=initial), captures, root=SCOPING,
        question="A cannot reach B via C.",
    )
    assert result.diagnostic_decision == "complete"
    assert reads == [("B", COMMAND), ("B", config)]
    assert [e.get("reason_code") for e in actions(store, "finish_diagnosis")] == [
        "INVESTIGATION_PENDING", "COVERAGE_REVIEW", None,
    ]


@pytest.mark.parametrize("failure", ["detection", "merge"])
@pytest.mark.parametrize("device", ["B", "D"])
async def test_feature_backlog_is_scoped(tmp_path, monkeypatch, device, failure):
    store = SQLiteDomainStore(tmp_path / "backlog.db")
    config = "display current-configuration"
    captures = {**CAPTURES, device: {**CAPTURES[device], config: "ospf 1\n"}}

    def fail(*args):
        raise RuntimeError("injected gap")

    if failure == "detection":
        monkeypatch.setattr(feature_enrichment, "detect_features", fail)
    else:
        monkeypatch.setattr(features, "publish_features", fail)

    def attempt(n, ctx):
        if n == 0:
            return [read(config, device)]
        if n == 1:
            return [FINISH]
        if n == 2:
            [error] = ctx["projection"]["feedback"]
            assert device == "B" and error["reason_code"] == "COVERAGE_INCOMPLETE"
            assert device in error["guidance"]
            return [ABSTAIN]
        assert n == 3
        return [close("R2")]

    result, _, reads = await run_captures(
        store, monkeypatch, workflow(attempt, initial=[update(checked())]), captures,
        root=SCOPING, question="A cannot reach B via C.",
    )
    assert reads == [("B", COMMAND), (device, config)]
    assert result.diagnostic_decision == ("complete" if device == "D" else "abstain")
    with store.transaction(write=False) as tx:
        pending, staged = tx.feature_backlog(CASE)
        assert bool(pending) == (failure == "detection")
        assert staged == ({device} if failure == "merge" else set())


@pytest.mark.parametrize("expire", [False, True])
async def test_indirect_basis_at_finish(tmp_path, monkeypatch, expire):
    store = SQLiteDomainStore(tmp_path / "source.db")
    fresh = anchors.observation_fresh
    extra = iter([[read(COMMAND, "D")],
                  [("record_evidence", {"observation_id": "O2", "line_ranges": [[1, 1]]})],
                  [("update_claim", {"claims": [claim("D down.", "E2")]})],
                  [("update_claim", {"claims": [claim("Peer down.", "C2@1")]})]])
    pin = []

    def attempt(n, ctx):
        if n == 0:
            return [request("H1", "E1"), WAIT]
        if n == 1:
            assert pin[0] in ctx["projection"]["material_refs"]
            assert "E2" not in ctx["projection"]["material_refs"]
            return [update(dict(checked(feature="Peer"), refs=pin, note="D down."))]
        if n == 2:
            assert rows(store)[1]["refs"] == [stored_pin(store, pin[0])]
            if expire:
                monkeypatch.setattr(anchors, "observation_fresh",
                                    lambda obs, now: obs.device != "D" and fresh(obs, now))
            return [FINISH]
        if n == 3:
            [error] = ctx["projection"]["feedback"]
            assert error["reason_code"] == "COVERAGE_INCOMPLETE"
            assert pin[0] in error["guidance"] and "Peer" in error["guidance"]
            return [update(item("B", "Peer", "INVESTIGATING", refs=[]))]
        if n == 4:
            assert not rows(store)[1]["refs"]
            return [update(checked(feature="Peer"))]
        assert n == 5
        return [FINISH]

    base = workflow(attempt, initial=[update(checked())])

    def respond(ctx):
        if ctx["capability"] == HVA and "Q2" in ctx["inbound"]:
            if step := next(extra, None):
                return step
            pin.append(ctx["projection"]["feedback"][0]["claims"][0])
            return [("inform", dict(receiver=GDA, note="Check D.", references=pin)),
                    inconclusive("Q2", "D down."), WAIT]
        return base(ctx)

    result, _, reads = await scenario(store, monkeypatch, respond)
    assert result.diagnostic_decision == "complete"
    assert reads == [("B", COMMAND), ("D", COMMAND)]
    assert len(actions(store, "finish_diagnosis")) == (2 if expire else 1)


async def test_empty_handoff_and_unrelated_turn(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "empty.db")
    def attempt(n, ctx):
        assert n == 0
        with store.transaction() as tx:
            tx.add_task(CASE, "T1", ())
            other = tx.add_instance(CASE, GDA, task_id="T1", fingerprint="fixture")
            tx.ensure_ledger_devices(CASE, "T1", ["B"])
            tx.claim_turn(CASE, other, "other")
            actor = ctx["instance_handle"]
            instances = tx.instances(CASE)
            assert any(r["status"] == "SUSPENDED" and r["hypothesis_id"]
                       for r in instances.values())
            assert dispatch.outstanding_work(tx, CASE, actor, instances) is None
            tx.end_turn(CASE, "other")
            tx.change_status(CASE, other, "RUNNING", "DONE")
        return [FINISH]

    result, _, _ = await scenario(store, monkeypatch, workflow(attempt, scope=()))
    assert result.diagnostic_decision == "complete"
    assert not rows(store) and rows(store, "T1") == [item(note="", refs=[])]


@pytest.mark.parametrize("order", ["read_first", "enroll_first", "restore"])
async def test_finish_with_config_before_topology(tmp_path, monkeypatch, order):
    store = SQLiteDomainStore(tmp_path / "no_node.db")
    command = "display current-configuration"
    captures = {**CAPTURES, "FW_01": {command: "ospf 1\nhrp enable\n"}}
    enroll = update(checked("FW_01"), checked("FW_01", "OSPF"))
    steps = [read(command, "FW_01"), enroll]
    if order == "enroll_first":
        steps.reverse()

    def attempt(n, ctx):
        if n < 2:
            if n == 1 and order == "read_first":
                assert not any(row["device"] == "FW_01"
                               for row in ctx["projection"]["diagnostic_ledger"])
            return [steps[n]]
        if n == 2:
            if order == "restore":
                with sqlite3.connect(store.path) as db:
                    deleted = db.execute("DELETE FROM diagnostic_ledger WHERE device='FW_01' "
                                         "AND feature='HRP'")
                    assert deleted.rowcount == 1
            return [FINISH]
        if n == 3:
            [review] = ctx["projection"]["feedback"]
            assert review["reason_code"] == "COVERAGE_REVIEW"
            return [FINISH]
        if n == 4:
            [error] = ctx["projection"]["feedback"]
            assert error["reason_code"] == "COVERAGE_INCOMPLETE"
            assert "FW_01 / HRP" in error["result"]["errors"][0]["guidance"]
            assert [r for r in rows(store) if r["device"] == "FW_01"] == [
                checked("FW_01"), item("FW_01", "HRP", note="", refs=[]), checked("FW_01", "OSPF"),
            ]
            return [update(checked("FW_01", "HRP"))]
        assert n == 5
        return [FINISH]

    result, _, reads = await run_captures(
        store, monkeypatch, workflow(attempt, initial=[update(checked())]), captures,
        root=SCOPING, question="A cannot reach B via C.",
    )
    assert result.diagnostic_decision == "complete"
    assert reads.count(("FW_01", command)) == 1
    with store.transaction(write=False) as tx:
        assert "FW_01" not in tx.topology(CASE).nodes
        assert set(tx.pending_features(CASE, "FW_01")) == {"OSPF", "HRP"}
