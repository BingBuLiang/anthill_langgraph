# Deprecated: Retained for regression testing.
"""Offline coverage checks across confirmed SDK inputs, restart and terminal audit."""

import json
import os
import sqlite3
from collections import defaultdict, deque
from functools import partial
from pathlib import Path

import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_device_features import create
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
from test_feature_recovery import deliver, fixture
from test_ledger_c4 import FINISH, checked, workflow
from test_ledger_w2 import request
from test_ledger_w4 import reviews, snapshot
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, inconclusive
from test_structural_assertions_k4 import SCOPING

from anthill.case.ledger import UpdateLedger, update_ledger
from anthill.case.records import current_epochs
from anthill.context.topology import topology_snapshot
from anthill.evidence.raw_outputs import RawOutputStore
from anthill.host import loop, runtime
from anthill.host.budget import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


async def test_enroll_after_shared_discovery_then_reopen_one_task(tmp_path):
    store = SQLiteDomainStore(tmp_path / "shared.db")
    root, _, batch = await fixture(store, node=False)
    with store.transaction() as tx:
        actors = {}
        for task in ("T1", "T2"):
            tx.add_task(CASE, task, ())
            actor = tx.add_instance(CASE, GDA, task_id=task, fingerprint="fixture")
            actors[task] = actor
            action = dict(batch[0], actor=actor, turn=f"read-{task}")
            tx.record(CASE, **action)
            deliver(tx, actor, [action], f"delivery-{task}")
        assert create(tx, root)["status"] == "UPDATED"
        assert len(tx.topology(CASE).nodes["CE"].properties["observed_features"]) == 1
        for task in ("T0", "T1", "T2"):
            assert not tx.ledger_entries(CASE, task)
        assert not tx.pending(CASE, root)

        def register(task, entry):
            view = partial(topology_snapshot, epochs=current_epochs(tx, CASE),
                           allow_model_raw_output=True)
            update_ledger(tx, CASE, actors[task], UpdateLedger.model_validate({"updates": [entry]}),
                          snapshot=view, material=None)

        pending = [item("CE", refs=[], note=""), item("CE", "OSPF", refs=[], note="")]
        for task in actors:
            register(task, item("CE"))
            assert tx.ledger_entries(CASE, task) == pending
        register("T1", item("CE", "OSPF", "IRRELEVANT", note="Task only covers VLAN tagging."))
        assert tx.ledger_entries(CASE, "T1")[1]["status"] == "IRRELEVANT"
        assert tx.ledger_entries(CASE, "T2") == pending
        register("T1", item("CE", "OSPF", "INVESTIGATING", note="Check new scope."))
    assert rows(store, "T1")[1]["status"] == "INVESTIGATING"
    assert rows(store, "T2") == pending and not rows(store)


async def test_inform_before_handoff_then_explicit_fourth_device(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "handoff.db")
    steps = [
        [topology(), ("inform", {"receiver": "GDA", "note": "Checking scope."})],
        [query()], [handoff("A", "B", "C")],
    ]
    menus = []

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            return steps.pop(0)
        if "update_ledger" not in menus[-1]:
            assert not rows(store)
            return [update(item("D")), WAIT]
        if len(actions(store)) == 1:
            assert {row["device"] for row in ctx["projection"]["diagnostic_ledger"]} == set("ABC")
            return [update(item("D"))]
        assert {row["device"] for row in ctx["projection"]["diagnostic_ledger"]} == set("ABCD")
        return [WAIT]

    await scenario(store, monkeypatch, respond, menus=menus, readable=set("ABCD"))
    assert [a["outcome"] for a in actions(store)] == ["REJECTED", "EXECUTED"]
    assert actions(store)[0]["reason_code"] == "POLICY_DENIED"
    assert [r["device"] for r in rows(store)] == list("ABCD")


async def test_compact_review_then_locate_each_gap_after_restart(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "compact.db")
    run, dispatch = runtime.run_case, loop.dispatch
    names = ["OSPF", "VRRP"]

    def count(messages, tools):
        # As in W3, simulate provider pressure without changing the capacity limit.
        ctx = json.loads(messages[-1]["content"])
        if ctx.get("capability") == GDA:
            device = next(row for row in ctx["projection"]["diagnostic_ledger"]
                          if row["device"] == "B")
            if device.get("refs") or any(
                f["status"] == "INVESTIGATED" for f in device.get("features", ())
            ):
                return 9000
        return 100

    def interrupt(tx, case, turn, ordinal, **kwargs):
        confirmed = tx.confirmed(case, tx.execution(case)[0])
        if any(e["kind"] == "coverage_review" for _, e in confirmed):
            raise RuntimeError("restart after review")
        return dispatch(tx, case, turn, ordinal, **kwargs)

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "dispatch", interrupt)
            with pytest.raises(RuntimeError, match="restart after review"):
                await run(db, case, **kwargs)
        assert snapshot(store) is None
        return await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)

    def attempt(n, ctx):
        view = ctx["projection"]
        device = next(row for row in view["diagnostic_ledger"] if row["device"] == "B")
        assert "refs" not in device
        pending = names if n <= 2 else names[1:] if n <= 4 else []
        assert device.get("features", []) == [
            {"feature": name, "status": "PENDING"} for name in pending
        ]
        if n == 1:
            review = ctx["events"][0]["system"]
            assert review["open_items"] == [item(feature=name) for name in names]
        if n in (2, 4):
            [error] = view["feedback"]
            assert error["reason_code"] == "COVERAGE_INCOMPLETE"
            name = names[n // 2 - 1]
            assert f"B / {name} is PENDING" in error["result"]["errors"][0]["guidance"]
            return [update(checked(feature=name))]
        assert n in (0, 1, 3, 5)
        return [FINISH]

    initial = [update(checked(), *(item(feature=name) for name in names))]
    result, _, reads = await scenario(
        store, monkeypatch, workflow(attempt, initial=initial), inbox_capacity=1,
        provider_options={"provider_input_token_count": count},
    )
    assert result.diagnostic_decision == "complete"
    assert reads == [("B", COMMAND)]
    assert list(map(len, reviews(store))) == [0, 1]
    assert [a.get("reason_code") for a in actions(store, "finish_diagnosis")] == [
        "COVERAGE_REVIEW", "COVERAGE_INCOMPLETE", "COVERAGE_INCOMPLETE", None,
    ]
    audit = snapshot(store)
    assert audit and audit["results"] == ["R1"]
    assert audit["tasks"]["T0"] == [checked(), *(checked(feature=name) for name in names)]


async def test_read_config_and_finish_then_review_detected_features(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "discover.db")
    config = "display current-configuration"
    captures = {**CAPTURES, "B": {**CAPTURES["B"], config: "ospf 1\nvlan 110\nvrrp vrid 5\n"}}
    findings = {
        "OSPF": "Process 1 is configured.",
        "VLAN": "VLAN 110 is configured.",
        "VRRP": "VRID 5 is configured.",
    }
    names = list(findings)
    reviewed = [item("B", f, "INVESTIGATED", note=note, refs=["E2"])
                for f, note in findings.items()]

    def attempt(n, ctx):
        if n == 0:
            return [read(config, "B"), FINISH]
        if n == 1:
            feedback = ctx["projection"]["feedback"]
            assert feedback[0]["outcome"] == "EXECUTED"
            assert feedback[1]["reason_code"] == "FINISH_SEPARATE_TURN_REQUIRED"
            return [
                ("record_evidence", {"observation_id": "O2", "line_ranges": [[1, 3]]}),
                update(checked(), checked(feature="IPv4 routing"), checked(feature="L2/VLAN")),
            ]
        if n == 2:
            assert ctx["events"][0]["system"]["added_features"] == names
            return [FINISH]
        if n == 3:
            assert ctx["events"][0]["system"]["open_items"] == [item(feature=f) for f in names]
            return [update(*reviewed)]
        assert n == 4
        return [FINISH]

    result, _, reads = await run_captures(
        store, monkeypatch, workflow(attempt, initial=[update(checked())]),
        captures, root=SCOPING, question="A cannot reach B via C.",
    )
    assert result.diagnostic_decision == "complete"
    assert reads == [("B", COMMAND), ("B", config)]
    assert len(rows(store)) == 6
    assert all(entry in rows(store) for entry in reviewed)
    assert len(actions(store, "request")) == 1


@pytest.mark.parametrize("relevant", [True, False])
async def test_inform_about_another_instance_and_reassess(tmp_path, monkeypatch, relevant):
    store = SQLiteDomainStore(tmp_path / "instance.db")
    first = dict(checked(feature="OSPF"), note="Process 1 uses B's failed interface.")
    unresolved = item("B", "OSPF", "UNRESOLVED", refs=["E1"],
                      note="Cannot verify whether process 2 alters the return path.")
    saved = []

    def attempt(n, ctx):
        if n == 0:
            with store.transaction(write=False) as tx:
                saved.append(tx.saved_result(CASE, "R1"))
            assert saved[0]
            return [request("H1", "E1"), WAIT]
        if n == 1:
            inform, report = [e["message"] for e in ctx["events"]]
            assert inform["primitive"] == "INFORM" and report["primitive"] == "REPORT"
            assert rows(store) == [checked(), first]
            if relevant:
                return [update(item("B", "OSPF", "INVESTIGATING", refs=["E1"],
                                    note=inform["note"]))]
            return [update(dict(first, note="Process 2 is isolated from the affected path."))]
        if n == 2 and relevant:
            assert rows(store)[1] == item("B", "OSPF", "INVESTIGATING", refs=["E1"],
                                          note="Process 2 may affect the return path.")
            return [update(unresolved)]
        if n == 3 and relevant:
            assert rows(store)[1] == unresolved
            device = next(row for row in ctx["projection"]["diagnostic_ledger"]
                          if row["device"] == "B")
            assert device["features"] == [
                {"feature": "OSPF", "status": "UNRESOLVED",
                 "note": unresolved["note"], "refs": ["E1"]}
            ]
        return [FINISH] if n <= 3 else [WAIT]

    base = workflow(attempt, initial=[update(checked(), first)])

    def respond(ctx):
        if ctx["capability"] == HVA and "Q2" in ctx["inbound"]:
            note = "Process 2 may affect the return path." if relevant else (
                "Process 2 has an unknown neighbor in an isolated VRF."
            )
            return [("inform", dict(receiver=GDA, note=note)), inconclusive("Q2", note), WAIT]
        return base(ctx)

    result, _, _ = await scenario(store, monkeypatch, respond)
    assert result.diagnostic_decision == "complete"
    assert len(rows(store)) == 2
    assert rows(store)[1] == (unresolved if relevant else
                              dict(first, note="Process 2 is isolated from the affected path."))
    assert [e["outcome"] for e in actions(store, "finish_diagnosis")] == ["ACCEPTED"]
    with store.transaction(write=False) as tx:
        assert tx.saved_result(CASE, "R1") == saved[0]
        assert not any(e["kind"] == "feature_discovered" for e in tx.diagnosis_events(CASE))


async def test_last_call_cannot_force_complete(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "budget.db")
    result, wires, _ = await scenario(
        store, monkeypatch, workflow(lambda n, ctx: [FINISH]),
        quotas={BudgetResource.LLM_CALL: 12, BudgetResource.NETWORK_READ: 1},
    )
    audit = snapshot(store)
    assert audit and audit["reason"] == "BUDGET_EXHAUSTED"
    assert not audit["results"] and result.diagnosis_result is None
    assert audit["tasks"]["T0"] == [item(note="", refs=[])]
    assert len(wires) == 12
    assert [a["reason_code"] for a in actions(store, "finish_diagnosis")] == [
        "COVERAGE_REVIEW", "COVERAGE_INCOMPLETE",
    ]
    with store.transaction(write=False) as tx:
        assert tx.saved_result(CASE, "R1")
        assert tx.budget(CASE)[1].used[BudgetResource.LLM_CALL] == len(wires)
        assert all(r["status"] == "DONE" for r in tx.instances(CASE).values())


async def test_q37_original_actions_cannot_close_detected_features(tmp_path, monkeypatch):
    """Replay recorded decisions against today's Host, never the archived terminal state."""
    root = Path(os.environ.get("ANTHILL_TRACE_ROOT", ".anthill/ctbench")) / "20261220-113907-Q37"
    if not root.is_dir():
        pytest.skip("Private Q37 handoff archive unavailable")
    wire = json.loads((root / "sdk/0034-request.json").read_bytes())["body"]
    original = json.loads(wire["messages"][-1]["content"])
    view = original["projection"]
    archived_devices = set(view["diagnostic_ledger"])
    detected = {
        (node["id"], feature["value"])
        for node in view["topology"]["nodes"]
        for feature in node.get("properties", {}).get("observed_features", [])
    }
    assert len(archived_devices) == 9 and len(detected) == 41
    assert ("CHINAUNICOM_SW", "STATIC_ROUTE") not in detected
    expected = {(d, None) for d in archived_devices} | detected

    uri = (root / "state.sqlite3").resolve().as_uri() + "?mode=ro&immutable=1"
    turns = defaultdict(deque)
    with sqlite3.connect(uri, uri=True) as db:
        observations = [json.loads(v) for v, in db.execute("SELECT payload FROM observations")]
        events = {i: json.loads(v) for i, v in db.execute(
            "SELECT sequence, payload FROM diagnosis_events ORDER BY sequence"
        )}
        for event in events.values():
            if event["kind"] == "response":
                reply, = db.execute(
                    "SELECT reply FROM model_turns WHERE turn=?", (event["turn"],)
                ).fetchone()
                turns[event["actor"]].append(json.loads(reply)["tool_calls"])
    raw = RawOutputStore(root / "state.sqlite3.raw_outputs", observations[0]["case_id"])
    captures, platforms = {}, {}
    for obs in observations:
        device = obs["device"]
        platforms[device] = obs["payload"]["platform"]
        stream = next(r for r in obs["raw_output_refs"] if r["stream"] == "stdout")
        captures.setdefault(device, {})[obs["request"]["command"]] = raw.read_capture(
            stream["digest"], stream["captured_bytes"], account=lambda _: None,
        ).decode()

    store = SQLiteDomainStore(tmp_path / "q37.db")
    bindings = {}
    first = True

    def respond(ctx):
        nonlocal first
        if ctx["capability"] == GDA and first:
            first = False
            assert {(r["device"], r["feature"], r["status"]) for r in rows(store)} == {
                (d, f, "PENDING") for d, f in expected
            }
            visible = ctx["projection"]["diagnostic_ledger"]
            assert {row["device"] for row in visible} == archived_devices
            assert all(row["status"] == "PENDING" for row in visible)
            assert {(row["device"], feature["feature"], feature["status"])
                    for row in visible for feature in row.get("features", ())} == {
                        (device, feature, "PENDING") for device, feature in detected
                    }

            # Replay the original decisions after acquiring the formerly implicit sources.
            cited = set()
            for batch in turns[ctx["instance_handle"]]:
                for call in batch:
                    args = json.loads(call["function"]["arguments"])
                    cited.update(args.get("sources", ()))
                    for item in args.get("items", ()):
                        cited.update(item.get("refs", ()))
                    for hypothesis in args.get("hypotheses", ()):
                        cited.update(hypothesis.get("sources", ()))
            needed = cited & {row["material_ref"] for row in view["evidence_bodies"]}
            index = ctx["projection"]["evidence_index"]
            assert needed <= {r["version_ref"] for r in index if not r["referenceable"] and r["consumption"] == "INDEX_ONLY"}
            return [("inspect_evidence", {"ref": ref}) for ref in sorted(needed)]

        actor = ctx["instance_handle"]
        if not turns[actor]:
            if len(actions(store, "finish_diagnosis")) == 1:
                assert ctx["projection"]["feedback"][0]["reason_code"] == "COVERAGE_REVIEW"
                review = ctx["events"][0]["system"]["open_items"]
                assert {(r["device"], r["feature"]) for r in review} == detected
                return [FINISH]
            return [WAIT]

        # Resolve only run-specific identities, preserving the model's statements and choices.
        if ctx["capability"] != SCOPING:
            for seq, field in ((314, "hypotheses"), (463, "claims"), (470, None)):
                old = events[seq]
                if new := actions(store, old["name"]):
                    if field:
                        bindings.update(zip(old["result"][field], new[0]["result"][field],
                                            strict=True))
                    else:
                        bindings[old["message_id"]] = new[0]["message_id"]
        calls = []
        for call in turns[actor].popleft():
            function = call["function"]
            args = function["arguments"]
            for before, after in bindings.items():
                args = args.replace(before, after)
            calls.append((function["name"], json.loads(args)))
        return calls

    result, _, reads = await run_captures(
        store, monkeypatch, respond, captures, platforms=platforms, root=SCOPING,
        question=original["task"], output_spec=original["requested_output"],
        quotas={BudgetResource.LLM_CALL: 70, BudgetResource.NETWORK_READ: 40},
    )
    assert not first and not any(turns.values())
    assert len(reads) == len(observations) == 32
    assert [e["result"]["entries_changed"] for e in actions(store)] == [9, 16]
    assert [e["reason_code"] for e in actions(store, "finish_diagnosis")] == [
        "COVERAGE_REVIEW", "COVERAGE_INCOMPLETE",
    ]
    audit = snapshot(store)
    assert audit and not audit["results"] and result.diagnosis_result is None
    ledger = audit["tasks"]["T0"]
    assert len(ledger) == 57
    assert {(r["device"], r["feature"]) for r in ledger if r["status"] == "PENDING"} == detected
    assert sum(r["status"] == "INVESTIGATED" for r in ledger) == 16
    with store.transaction(write=False) as tx:
        saved = tx.saved_result(CASE, "R1")
        assert saved and saved["proposal"]["locations"][0]["device"] == "CHINAUNICOM_SW"
        assert "10.1.110.0/24" in saved["proposal"]["summary"]
