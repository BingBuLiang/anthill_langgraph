"""Offline SDK, dispatch, recovery and SQLite coverage for the diagnostic ledger."""

import sqlite3
from collections import Counter

import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_runtime_evaluation import CASE, GDA, HVA, RECORD_SAMPLE, WAIT, stored_pin
from test_structural_assertions_k4 import SCOPING, record_nodes

from anthill.case.ledger import initialize_ledger
from anthill.contracts.errors import ContractViolation
from anthill.host import loop, runtime
from anthill.host.instances import create_agent
from anthill.host.tools import tool_arguments
from anthill.infrastructure.diagnosis_trace import terminal_ledger
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore

COMMAND = "display interface brief"
CAPTURES = {key: {COMMAND: f"{key} interface down."} for key in "ABCDE"}


def item(device="B", feature=None, status="PENDING", **edits):
    return dict(device=device, feature=feature, status=status, **edits)


def update(*items):
    entries = [dict(item) for item in items]
    for entry in entries:
        if entry.get("feature") is None:
            entry.pop("feature", None)
    return "update_ledger", {"updates": entries}


def checked_progress(entries):
    ids = [row["item_id"] for row in entries]
    assert len(set(ids)) == len(ids)
    assert all(key.startswith("L") and key[1:].isdigit() for key in ids)
    return [{k: v for k, v in row.items() if k != "item_id"} for row in entries]


def rows(store, task="T0"):
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        return checked_progress(tx.ledger_entries(CASE, task))


def device_view(ctx, device):
    return next(row for row in ctx["projection"]["diagnostic_ledger"]
                if row["device"] == device)


def actions(store, name="update_ledger") -> list[dict]:
    with store.transaction(write=False) as tx:
        return [e for e in tx.diagnosis_events(CASE)
                if e["kind"] == "action" and e["name"] == name]


def topology():
    return record_nodes(
        ["task:question"], *(dict(id=d, type="device") for d in "ABCDEX"),
        dict(id="port", type="interface", properties={"device": "C"}),
        basis="unresolved", note="Check the named devices.",
        relations=[dict(source="A", relation="connected_to", target="B")],
    )


def handoff(*refs):
    return "handoff", {"receiver": "GDA", "references": list(refs)}


async def scenario(store, monkeypatch, respond, **options):
    return await run_captures(
        store, monkeypatch, respond, CAPTURES, root=SCOPING, question="A cannot reach B via C.",
        **options,
    )


@pytest.mark.parametrize("refs", [("A", "B", "C"), ("e1", "port", "unknown")])
async def test_handoff_batch_and_replay(tmp_path, monkeypatch, refs):
    store = SQLiteDomainStore(tmp_path / "scope.db")
    turns = Counter()
    batch = update(*(item("B", f, note="Check forwarding") for f in ("NAT", "Routing", "PBR")))
    initial = [item(d, refs=[], note="") for d in "ABC"]
    bodies = []

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == SCOPING:
            return {1: [topology()], 2: [query()], 3: [handoff(*refs)]}[n]
        if n == 1:
            assert rows(store) == initial
            return [batch, read(COMMAND, "B")]
        if n == 2:
            assert len(rows(store)) == 6
            existing = device_view(ctx, "B")["features"]
            return [update(*(dict(item_id=r["item_id"], status="PENDING") for r in existing)),
                    RECORD_SAMPLE]
        if n == 3:
            return [update(dict(item_id=device_view(ctx, "B")["item_id"], status="INVESTIGATED",
                                note="B interface down", refs=["E1"]))]
        return [WAIT]

    await scenario(store, monkeypatch, respond, submitted=bodies)
    assert turns[GDA] >= 3
    assert [e["feedback"]["status"] for e in actions(store)] == [
        "UPDATED", "UNCHANGED", "UPDATED",
    ]
    with store.transaction() as tx:
        pins = tx.tasks(CASE)["T0"]
        assert all("unknown" not in pin for pin in pins)
        initialize_ledger(tx, CASE, "T0", pins)
        event = actions(store)[0]
        assert loop.dispatch(tx, CASE, event["turn"], event["ordinal"],
                             roles=None, authorize=None, resolve=None) == event
    assert rows(store) == [
        initial[0], item(status="INVESTIGATED", note="B interface down", refs=["E1"]),
        *(item("B", f, refs=[], note="Check forwarding") for f in ("NAT", "PBR", "Routing")), initial[2],
    ], actions(store)
    with sqlite3.connect(store.path) as db:
        for feature in (None, "NAT"):
            with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
                db.execute("INSERT INTO diagnostic_ledger SELECT * FROM diagnostic_ledger "
                           "WHERE device='B' AND feature IS ?", (feature,))
    schema = next(t["function"] for t in bodies[-1]["tools"]
                  if t["function"]["name"] == "update_ledger")["parameters"]
    entry = schema["$defs"]["LedgerEntry"]
    assert set(entry["properties"]) == {
        "item_id", "device", "feature", "scope", "context", "question", "status", "refs", "note",
    }
    assert entry["required"] == ["status"]
    assert schema["properties"]["updates"]["minItems"] == 1


async def test_readable_device_missing_from_topology(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "incomplete.db")
    turns = Counter()
    firewall = item("FW_01", "OSPF", "INVESTIGATING")

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == SCOPING:
            return {1: [topology()], 2: [query()], 3: [handoff("B")]}[n]
        if n == 1:
            return [update(firewall, item("X"))]
        if n == 2:
            assert rows(store) == [item(refs=[], note="")]
            return [update(firewall)]
        ledger = ctx["projection"]["diagnostic_ledger"]
        fw = next(row for row in ledger if row["device"] == "FW_01")
        assert fw["status"] == "PENDING"
        assert fw["features"][0]["status"] == "INVESTIGATING"
        return [WAIT]

    await run_captures(store, monkeypatch, respond, {**CAPTURES, "FW_01": CAPTURES["A"]},
                       root=SCOPING, question="A cannot reach B via C.")
    assert turns[GDA] >= 3
    rejected, accepted = actions(store)
    assert [issue["path"] for issue in rejected["feedback"]["errors"]] == ["updates[1].device"]
    assert "readable_devices" in rejected["feedback"]["errors"][0]["message"]
    assert accepted["feedback"]["status"] == "UPDATED"
    with store.transaction(write=False) as tx:
        assert "FW_01" not in tx.topology(CASE).nodes


async def test_atomic_rejections_and_reopening(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "edits.db")
    turns = Counter()
    first = item("D", "NAT", "IRRELEVANT", note="Outside task scope")
    invalid = [
        (update(first, item("d", " NAT ")), "updates[1].feature"),
        (update(first, item("X")), "updates[1].device"),
        (update(first, item("A", "  ")), "updates[1].feature"),
        (update(first, item("A", refs=["E1"])), "updates[1].refs[0]"),
        (update(first, item("A", status="NORMAL")), "updates[1].status"),
        (update(first, item("A", refs=None)), "updates[1].refs"),
        (update(first, item("A", note=3)), "updates[1].note"),
        (update(), "updates"),
    ]

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == SCOPING:
            return {1: [topology()], 2: [query()], 3: [handoff("B")]}[n]
        if n <= 2:
            return [call for call, _ in invalid[(n-1)*4:n*4]]
        if n == 3:
            assert rows(store) == [item(refs=[], note="")]
            return [update(first, item("D", status="IRRELEVANT", note="Outside task scope")),
                    update(item("E", status="UNRESOLVED", note="Unknown return path"),
                           item("E", "Routing")),
                    update(item("A", "Routing", "IRRELEVANT", note="Outside task scope"))]
        if n == 4:
            assert [r["status"] for r in rows(store)] == [
                "PENDING", "IRRELEVANT", "PENDING", "IRRELEVANT", "IRRELEVANT",
                "UNRESOLVED", "PENDING",
            ]
            return [update(item("D", "NAT"), item("D", "地址转换"), item("D", "nat"))]
        return [WAIT]

    await scenario(store, monkeypatch, respond)
    rejected = actions(store)[:len(invalid)]
    assert all(e["feedback"]["status"] == "FAILED" for e in rejected)
    assert [e["feedback"]["errors"][0]["path"].replace(".1.", "[1].")
            for e in rejected] == [path for _, path in invalid]
    assert [(r["feature"], r["status"]) for r in rows(store) if r["device"] == "D"] == [
        (None, "IRRELEVANT"), ("NAT", "PENDING"), ("nat", "PENDING"), ("地址转换", "PENDING"),
    ]


async def test_duplicate_device_updates_rejected_atomically(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "duplicate-device.db")
    turns = Counter()
    initial = [item(refs=[], note="")]
    batch = update(item("D", "NAT", "INVESTIGATING"),
                   item("B", status="INVESTIGATING"),
                   item(" b ", status="UNRESOLVED", note="Duplicate"))

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == SCOPING:
            return {1: [topology()], 2: [query()], 3: [handoff("B")]}[n]
        if n == 1:
            assert rows(store) == initial
            return [batch]
        [event] = actions(store)
        feedback = event["feedback"]
        assert feedback["status"] == "FAILED", event
        assert [error["path"] for error in feedback["errors"]] == ["updates[2].feature"]
        assert "once" in feedback["errors"][0]["message"]
        assert rows(store) == initial
        return [WAIT]

    await scenario(store, monkeypatch, respond)
    assert turns[GDA] >= 2
    [event] = actions(store)
    assert event["feedback"]["status"] == "FAILED"
    assert rows(store) == initial


async def test_wire_authority_and_knowledge(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "knowledge.db")
    turns, menus, pins = Counter(), [], {}
    turn = loop._turn

    async def add_foreign_task(db, case, actor, row, roles, *args, **kwargs):
        if "c" in pins and "foreign" not in pins:
            with db.transaction() as tx:
                tx.add_task(case, "T1", ())
                pins["foreign"] = create_agent(tx, case, roles.get(GDA), task_id="T1").agent_id
        return await turn(db, case, actor, row, roles, *args, **kwargs)

    monkeypatch.setattr(loop, "_turn", add_foreign_task)
    denied = update(item(status="INVESTIGATED"))

    def respond(ctx):
        role = ctx["capability"]
        if ctx["instance_handle"] == pins.get("foreign"):
            return [update(item("A"), item(refs=[pins["c"]])), WAIT]
        turns[role] += 1
        n = turns[role]
        feedback = ctx["projection"]["feedback"]
        assert ("update_ledger" in menus[-1]) == (role == GDA)
        assert ("record_claims" in menus[-1]) == (role == HVA)
        if role == SCOPING:
            return {1: [topology(), denied], 2: [query()], 3: [handoff("B")]}[n]
        if role == HVA:
            assert rows(store) == [item(refs=[], note="")]
            if n == 1:
                return [denied, read(COMMAND, "D")]
            if n == 2:
                return [RECORD_SAMPLE]
            if n == 3:
                return [("record_claims", {"claims": [
                    {"statement": "D is down.", "sources": ["E1"]},
                ]})]
            pins["c"] = feedback[0]["result"]["claims"][0]
            return [("report", {"request_id": "Q1", "references": ["C1"],
                                "coverage": "PARTIAL", "verdict": "SUPPORTED",
                                "reason": "D is down."}), WAIT]
        if n == 1:
            return [("record_hypotheses", {"hypotheses": [{"mechanism": "D blocks B."}]})]
        if n == 2:
            pins["h"] = feedback[0]["result"]["hypotheses"][0]
            return [("request", {"receiver": "HVA", "hypothesis": "H1"}), WAIT]
        if n == 3:
            assert rows(store) == [item(refs=[], note="")]
            assert ctx["events"][0]["message"]["primitive"] == "REPORT"
            return [read(COMMAND, "B")]
        if n == 4:
            return [("record_evidence", {"observation_id": "O2", "line_ranges": [[1, 1]]}),
                    update(item("A"), item(refs=["E2"]))]
        if n == 5:
            assert rows(store) == [item(refs=[], note="")]
            return [update(item(refs=["E1", pins["c"], pins["h"]], note="check")),
                    update(item(status="INVESTIGATING"))]
        if n == 6:
            assert rows(store) == [item(status="INVESTIGATING",
                                        refs=["E1", stored_pin(store, pins["c"]),
                                              stored_pin(store, pins["h"])], note="check")]
            return [update(item(refs=[pins["h"]], note="revised")),
                    ("revise_hypothesis", {"ref": pins["h"], "mechanism": "D blocks path."})]
        if n == 7:
            assert rows(store) == [item(refs=[stored_pin(store, pins["h"])], note="revised")]
            assert feedback[1]["result"]["current"].endswith("@2")
            device = next(row for row in ctx["projection"]["diagnostic_ledger"]
                          if row["device"] == "B")
            assert device == {
                "device": "B",
                "status": "PENDING",
                "note": "revised",
                "unavailable_refs": [pins["h"]],
            }
            return [update(item(refs=[pins["h"]])), update(item(note=""))]
        if n == 8:
            assert [event["status"] for event in feedback] == ["FAILED", "FAILED"]
            assert "refs: []" in feedback[1]["errors"][0]["message"]
            assert rows(store) == [item(refs=[stored_pin(store, pins["h"])], note="revised")]
            return [update(item(refs=[], note="kept")), update(item(refs=[]))]
        return [WAIT]

    _, _, reads = await scenario(store, monkeypatch, respond, menus=menus)
    assert reads == [("D", COMMAND), ("B", COMMAND)]
    assert rows(store) == [item(refs=[], note="kept")]
    assert not rows(store, "T1")
    foreign = [e for e in actions(store) if e["actor"] == pins["foreign"]]
    assert foreign[0]["feedback"]["status"] == "FAILED"
    [foreign_error] = foreign[0]["feedback"]["errors"]
    assert foreign_error["path"] == "updates[1].refs[0]"
    assert "Use a delivered Claim or Hypothesis version_ref." in foreign_error["message"]
    assert [e.get("reason_code") for e in actions(store)[:2]] == ["POLICY_DENIED", "POLICY_DENIED"]


async def test_transaction_fault_and_committed_prefix(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "restart.db")
    run, dispatch, upsert = runtime.run_case, loop.dispatch, DomainTransaction.upsert_ledger
    turns = Counter()

    def fail(tx, case, task, entries):
        upsert(tx, case, task, [next(iter(entries))])
        raise RuntimeError("after one write")

    def interrupt(tx, case, turn, ordinal, **kwargs):
        if ordinal == 1 and tx.actions(case, turn)[0]["name"] == "update_ledger":
            raise RuntimeError("after commit")
        return dispatch(tx, case, turn, ordinal, **kwargs)

    async def restart(store, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "dispatch", interrupt)
            with pytest.raises(RuntimeError, match="after commit"):
                await run(store, case, **kwargs)
        assert rows(store) == [item(status="UNRESOLVED", refs=[], note="open")]
        with monkeypatch.context() as fault:
            fault.setattr(DomainTransaction, "upsert_ledger", fail)
            return await run(SQLiteDomainStore(store.path), case, **kwargs | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == SCOPING:
            return {1: [topology()], 2: [query()], 3: [handoff("B")]}[n]
        if n == 1:
            return [update(item(status="UNRESOLVED", note="open")),
                    update(item(status="INVESTIGATING"), item("D", "NAT"))]
        ledger = ctx["projection"]["diagnostic_ledger"]
        assert ledger == [{"device": "B", "status": "UNRESOLVED", "note": "open"}]
        return [WAIT]

    await scenario(store, monkeypatch, respond)
    assert [e["outcome"] for e in actions(store)] == ["EXECUTED", "FAILED"]
    with store.transaction(write=False) as tx:
        audit = terminal_ledger(tx, CASE)
        assert audit and audit["tasks"]["T0"] == [item(status="UNRESOLVED", refs=[], note="open")]
    assert rows(store) == [item(status="UNRESOLVED", refs=[], note="open")]


def test_schema_33_not_migrated(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version=33")
    original = path.read_bytes()
    for read_only in (False, True):
        with pytest.raises(ContractViolation, match="unsupported SQLite schema version 33"):
            SQLiteDomainStore(path, read_only=read_only)
    assert path.read_bytes() == original


async def test_inform_before_transfer_and_denied_scope(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "inform.db")
    turns, menus = Counter(), []

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == SCOPING:
            if n == 1:
                return [topology(), ("inform", {"receiver": "GDA", "note": "Checking scope."})]
            if n == 2:
                return [query(), handoff("unknown")]
            assert n == 3
            assert rows(store) == []
            return [handoff("A", "X")]
        if n == 1:
            assert "update_ledger" not in menus[-1] and rows(store) == []
            return [update(item()), WAIT]
        assert "update_ledger" in menus[-1]
        return [WAIT]

    await scenario(store, monkeypatch, respond, menus=menus)
    assert [e["outcome"] for e in actions(store, "handoff")] == ["REJECTED", "ACCEPTED"]
    assert actions(store)[0]["reason_code"] == "POLICY_DENIED"
    assert rows(store) == [item("A", refs=[], note="")]


async def test_forced_empty_transfer(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "empty.db")

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            return [handoff()]
        assert ctx["projection"]["diagnostic_ledger"] == []
        return [WAIT]

    await scenario(store, monkeypatch, respond)
    assert actions(store, "handoff")[-1]["transferred"]
    assert not rows(store)


async def test_task_isolation_and_nonowner(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "tasks.db")
    turn = loop._turn
    actors, menus, turns = {}, [], Counter()

    async def provision(db, case, actor, row, roles, *args, **kwargs):
        if row["capability"] == GDA and not actors:
            with db.transaction() as tx:
                actors["root"] = actor
                tx.add_task(case, "T1", ())
                actors["other"] = create_agent(tx, case, roles.get(GDA), task_id="T1").agent_id
                actors["rogue"] = create_agent(tx, case, roles.get(GDA), task_id="T0").agent_id
        return await turn(db, case, actor, row, roles, *args, **kwargs)

    monkeypatch.setattr(loop, "_turn", provision)

    def respond(ctx):
        actor = ctx["instance_handle"]
        turns[actor] += 1
        n = turns[actor]
        if ctx["capability"] == SCOPING:
            return {1: [topology()], 2: [query()], 3: [handoff("B")]}[n]
        assert ("update_ledger" in menus[-1]) == (actor != actors["rogue"])
        if n == 1:
            if actor == actors["rogue"]:
                assert "diagnostic_ledger" not in ctx["projection"]
                return [update(item("B", "NAT")), WAIT]
            note = "primary" if actor == actors["root"] else "other"
            return [update(item("B", "NAT", note=note))]
        [feature] = device_view(ctx, "B")["features"]
        assert feature["note"] == ("primary" if actor == actors["root"] else "other")
        return [WAIT]

    await scenario(store, monkeypatch, respond, menus=menus)
    assert rows(store)[1]["note"] == "primary"
    assert rows(store, "T1")[1]["note"] == "other"
    assert turns[actors["root"]] >= 2 and turns[actors["other"]] >= 2
    assert next(e for e in actions(store) if e["actor"] == actors["rogue"])[
        "reason_code"
    ] == "POLICY_DENIED"


async def test_scope_recoverable_without_ledger(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "scope-recovery.db")
    steps = [topology(), query(), handoff("e1", "port")]
    batch = [update(item("E"), item("X")), update(item(" d ", "OSPF")), WAIT]

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            return [steps.pop(0)]
        return batch if not ctx["projection"]["feedback"] else [WAIT]

    await scenario(store, monkeypatch, respond)
    assert [e["outcome"] for e in actions(store)] == ["EXECUTED", "EXECUTED"]
    assert {row["device"] for row in rows(store)} == set("ABCD")
    with sqlite3.connect(store.path) as db:
        db.execute("DELETE FROM diagnostic_ledger")
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        assert not tx.ledger_entries(CASE, "T0")
        edge, port = (tx.topology_at(CASE, pin) for pin in tx.tasks(CASE)["T0"])
        recovered = {edge.source, edge.target, port.properties["device"][0].value}
        for event in tx.diagnosis_events(CASE):
            if (event["kind"] != "action" or event["name"] != "update_ledger"
                    or event["outcome"] != "EXECUTED"):
                continue
            actor, reply, _ = tx.turn(CASE, event["turn"])
            assert actor == event["actor"] and tx.instances(CASE)[actor]["task_id"] == "T0"
            call = reply["tool_calls"][event["ordinal"]]
            _, args = tool_arguments(call, {"update_ledger"})
            if event.get("feedback", {}).get("status") == "UPDATED":
                recovered.update(entry["device"].strip().upper() for entry in args["updates"])
        assert recovered == set("ABCD")


@pytest.mark.parametrize("failure", ["enqueue", "ensure_ledger_features"])
async def test_handoff_enqueue_failure_rolls_back_task_and_ledger(tmp_path, monkeypatch, failure):
    store = SQLiteDomainStore(tmp_path / "transfer.db")
    run, original = runtime.run_case, getattr(DomainTransaction, failure)
    config = "display current-configuration"
    steps = [topology(), query(), handoff("e1")]
    expected = [item(d, refs=[], note="") for d in "AB"]
    if failure == "ensure_ledger_features":
        steps.insert(1, read(config, "B"))
        expected.append(item("B", "OSPF", refs=[], note=""))

    def interrupt(tx, case, *args):
        original(tx, case, *args)
        assert checked_progress(tx.ledger_entries(case, "T0")) == expected
        raise RuntimeError("interrupt transfer")

    async def restart(store, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(DomainTransaction, failure, interrupt)
            with pytest.raises(RuntimeError, match="interrupt transfer"):
                await run(store, case, **kwargs)
        with store.transaction(write=False) as tx:
            assert not tx.tasks(case) and not tx.ledger_entries(case, "T0")
            assert not tx.handoff_count(case)
            assert tx.instances(case)[tx.execution(case)[0]]["capability"] == SCOPING
        return await run(SQLiteDomainStore(store.path), case, **kwargs | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)

    def respond(ctx):
        return [steps.pop(0)] if ctx["capability"] == SCOPING else [WAIT]

    captures = CAPTURES if failure == "enqueue" else CAPTURES | {"B": {config: "ospf 1\n"}}
    await run_captures(store, monkeypatch, respond, captures,
                       root=SCOPING, question="A cannot reach B via C.")
    assert rows(store) == expected
    assert len(actions(store, "handoff")) == 1


async def test_ledger_reports_all_undelivered_refs_atomically(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "batch.db")
    turns = Counter()
    refs = ["E1", "E2", "E5"]
    batch = update(item("C", note="valid"), item("A", "VLAN", refs=refs[:2]),
                   item("B", refs=refs[2:]))

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == SCOPING:
            return {
                1: [read(COMMAND, "A")],
                2: [("record_evidence", {"observation_id": "O1", "line_ranges": [[i, i]]})
                    for i in range(1, 6)],
                3: [record_nodes(refs, *(dict(id=d, type="device") for d in "ABC"))],
                4: [query()],
                5: [handoff("A", "B", "C")],
            }[n]
        view = ctx["projection"]
        available = {r["version_ref"] for r in view["evidence_index"] if r["referenceable"]}
        if n == 1:
            assert not available
            return [batch]
        if n == 2:
            [error] = view["feedback"]
            assert error["status"] == "FAILED"
            assert [entry["path"] for entry in error["errors"]] == [
                "updates[1].refs[0]", "updates[1].refs[1]", "updates[2].refs[0]",
            ]
            assert all(f"Use inspect_evidence(ref='{ref}') first." in entry["message"]
                       for entry, ref in zip(error["errors"], refs, strict=True))
            assert rows(store) == [item(d, note="", refs=[]) for d in "ABC"]
            return [("inspect_evidence", {"ref": ref}) for ref in refs]
        if n == 3:
            assert available == set(refs)
            return [batch]
        return [WAIT]

    await run_captures(store, monkeypatch, respond, {"A": {COMMAND: "a\nb\nc\nd\ne\n"},
                                                     "B": CAPTURES["B"], "C": CAPTURES["C"]},
                       root=SCOPING, question="A cannot reach B via C.")
    assert [e["feedback"]["status"] for e in actions(store)] == ["FAILED", "UPDATED"]
