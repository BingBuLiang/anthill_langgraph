"""Exercise ledger judgments through real tool calls and confirmed offline inputs."""

from collections import Counter

import pytest
from test_ca_a_structural_discovery import query, read
from test_diagnostic_ledger import COMMAND, actions, checked_progress, handoff, item, rows, scenario, topology, update
from test_ledger_w2 import claim, hypothesis, record, request
from test_runtime_evaluation import CASE, GDA, HVA, RECORD_SAMPLE, WAIT, inconclusive, stored_pin
from test_structural_assertions_k4 import SCOPING

from anthill.case.ledger import LedgerTool
from anthill.evidence import anchors
from anthill.host.history import delivery_receipt, material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def by_id(step, ctx):
    for name, args in step:
        if name != "update_ledger":
            continue
        for edit in args["updates"]:
            for group in ctx["projection"]["diagnostic_ledger"]:
                if group["device"] != edit.get("device"):
                    continue
                for row in [group, *group.get("features", [])]:
                    if row.get("feature") == edit.get("feature") and not row.get("question"):
                        edit["item_id"] = row["item_id"]
                        edit.pop("device")
                        edit.pop("feature", None)
                        break
    return step


def script(*steps):
    scope = iter([[topology()], [query()], [handoff("B")]])
    general = iter(steps)
    return lambda ctx: next(scope) if ctx["capability"] == SCOPING else by_id(next(general, [WAIT]), ctx)


def check_rejected(event, path):
    assert event["outcome"] == "EXECUTED"
    feedback = event["feedback"]
    assert feedback["status"] == "FAILED"
    assert path in [error["path"] for error in feedback["errors"]]


@pytest.mark.parametrize("status", ["INVESTIGATED", "IRRELEVANT", "UNRESOLVED"])
async def test_fresh_note_on_insert_and_transition(tmp_path, monkeypatch, status):
    store = SQLiteDomainStore(tmp_path / "notes.db")
    previous = item("B", "Path", "INVESTIGATING", note="Check peer.", refs=["E1"])
    target = item("B", "Path", status)
    respond = script(
        [read(COMMAND, "D")], [RECORD_SAMPLE],
        [update(item("C"), target), update(previous)],
        [update(target), update(dict(target, note=" \t")), update(dict(target, note="Peer down."))],
        [update(target), update(dict(target, note=""))],
    )
    _, _, reads = await scenario(store, monkeypatch, respond)
    assert reads == [("D", COMMAND)]
    insert, start, omitted, blank, valid, same, clear = actions(store)
    check_rejected(insert, "updates[1].note")
    for event in (omitted, blank, clear):
        check_rejected(event, "updates[0].note")
    assert start["feedback"]["status"] == valid["feedback"]["status"] == "UPDATED"
    assert same["feedback"]["status"] == "UNCHANGED"
    assert rows(store) == [item(note="", refs=[]), dict(target, note="Peer down.", refs=["E1"])]


async def test_close_both_ways_and_reuse_one_observation(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "close.db")
    done = item(status="INVESTIGATED")
    excluded = item(status="IRRELEVANT")
    finding = dict(done, note="B interface down.", refs=["E1"])
    respond = script(
        [read(COMMAND, "B")], [RECORD_SAMPLE],
        [update(dict(done, note="No source.")),
         update(finding, dict(finding, feature="INTERFACE"), dict(finding, feature="Link"))],
        [update(excluded), update(dict(excluded, note=" ")),
         update(dict(excluded, note="Affected flow bypasses this interface."))],
        [update(done), update(dict(done, note=" ")), update(dict(done, note="B is down."))],
        [update(dict(done, refs=[])),
         update(item("A", status="IRRELEVANT", note="Excluded by task.", refs=[]))],
    )
    snapshots = []
    execute = LedgerTool.execute

    def capture(tool, arguments, context):
        before = context.ledger.tx.ledger_entries(CASE, "T0")
        result = execute(tool, arguments, context)
        snapshots.append((checked_progress(before), checked_progress(context.ledger.tx.ledger_entries(CASE, "T0"))))
        return result

    monkeypatch.setattr(LedgerTool, "execute", capture)

    _, _, reads = await scenario(store, monkeypatch, respond)
    assert reads == [("B", COMMAND)] and len(actions(store, "record_evidence")) == 1
    events = actions(store)
    assert len(events) == 10
    for i in (0, 8):
        check_rejected(events[i], "updates[0].refs")
    for i in (2, 3, 5, 6):
        check_rejected(events[i], "updates[0].note")
    assert [events[i]["feedback"]["status"] for i in (1, 4, 7, 9)] == ["UPDATED"] * 4
    initial = [item(note="", refs=[])]
    closed = [finding, dict(finding, feature="INTERFACE"), dict(finding, feature="Link")]
    irrelevant = [dict(excluded, note="Affected flow bypasses this interface.", refs=["E1"]),
                  *closed[1:]]
    revised = [dict(finding, note="B is down."), *closed[1:]]
    final = [item("A", status="IRRELEVANT", note="Excluded by task.", refs=[]), *revised]
    assert [snapshots[i] for i in (1, 4, 7, 9)] == [
        (initial, closed), (closed, irrelevant), (irrelevant, revised), (revised, final),
    ]
    assert rows(store) == [
        item("A", status="IRRELEVANT", note="Excluded by task.", refs=[]),
        dict(finding, note="B is down."), dict(finding, feature="INTERFACE"),
        dict(finding, feature="Link"),
    ]


async def test_hypothesis_only_and_non_evidence_rejected(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "links.db")
    scope = iter([[topology()], [query()], [handoff("B")]])
    turns = Counter()

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        if role == SCOPING:
            return next(scope)
        if turns[role] == 1:
            return [hypothesis("B drops traffic."), read(COMMAND, "B")]
        if turns[role] == 2:
            pin = ctx["projection"]["feedback"][0]["result"]["hypotheses"][0]
            return [update(item(status=s, refs=[pin], note="Only suspected."))
                    for s in ("INVESTIGATED", "IRRELEVANT", "INVESTIGATING")]
        if turns[role] == 3:
            return [update(item(status="INVESTIGATED", note="Checked.", refs=[ref]))
                    for ref in ("O1", "topology:node:B", "Q1")]
        return [WAIT]

    await scenario(store, monkeypatch, respond)
    done, irrelevant, link, *invalid = actions(store)
    for event in (done, irrelevant):
        check_rejected(event, "updates[0].refs")
    assert link["outcome"] == "EXECUTED" and link["feedback"]["status"] == "UPDATED"
    assert len(invalid) == 3
    for event in invalid:
        check_rejected(event, "updates[0].refs[0]")
    assert rows(store)[0]["status"] == "INVESTIGATING"


async def test_claim_original_receipt_expiry_and_reopening(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "indirect.db")
    scope = iter([[topology()], [query()], [handoff("B")]])
    turns, pins = Counter(), {}
    fresh = anchors.observation_fresh
    done = item(status="INVESTIGATED", note="D blocks B.")

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        view = ctx["projection"]
        if role == SCOPING:
            return next(scope)
        if role == HVA:
            if n == 1:
                return [read(COMMAND, "D")]
            if n == 2:
                return [RECORD_SAMPLE]
            if n == 3:
                return [record(claim("D down.", name="down"), claim("Path down.", "local:down"))]
            pins["claim"] = view["feedback"][0]["result"]["claims"][1]
            return [("inform", dict(receiver=GDA, references=[pins["claim"]], note="Check D.")),
                    inconclusive("Q1", "Other paths unknown."), WAIT]
        if n == 1:
            return [hypothesis("D blocks B.")]
        if n == 2:
            return [request("H1"), WAIT]
        ref = pins["claim"]
        if n == 3:
            assert ref in view["material_refs"] and "E1" not in view["material_refs"]
            return [update(dict(done, refs=[ref])), read(COMMAND, "B")]
        if n == 4:
            assert rows(store) == [dict(done, refs=[stored_pin(store, ref)])]
            return [("record_evidence", {"observation_id": "O2", "line_ranges": [[1, 1]]})]
        if n == 5:
            return [update(dict(done, refs=["E2", ref]),
                           dict(done, feature="Peer", refs=[ref]),
                           dict(done, feature="Return", refs=[ref]))]
        if n == 6:
            full = stored_pin(store, ref)
            assert rows(store) == [
                dict(done, refs=["E2", full]), dict(done, feature="Peer", refs=[full]),
                dict(done, feature="Return", refs=[full]),
            ]
            monkeypatch.setattr(anchors, "observation_fresh",
                                lambda obs, now: obs.device != "D" and fresh(obs, now))
            return [update(done), update(item(status="INVESTIGATING")),
                    update(dict(done, refs=[ref])),
                    update(item(status="INVESTIGATING", refs=[]),
                           item("B", "Peer", "PENDING", refs=["E2"]),
                           item("B", "Return", "UNRESOLVED", refs=[], note="Peer data expired."))]
        if n == 7:
            assert rows(store)[0] == item(status="INVESTIGATING", note=done["note"], refs=[])
            return [update(dict(done, refs=["E2"]))]
        return [WAIT]

    _, _, reads = await scenario(store, monkeypatch, respond)
    assert reads == [("D", COMMAND), ("B", COMMAND)]
    initial, mixed, stale, inherited, explicit, reopen, replace = actions(store)
    for event in (initial, mixed, reopen, replace):
        assert event["outcome"] == "EXECUTED"
        assert event["feedback"]["status"] == "UPDATED"
    for event in (stale, inherited):
        check_rejected(event, "updates[0].refs[1]")
    check_rejected(explicit, "updates[0].refs[0]")
    with store.transaction(write=False) as tx:
        owner = tx.execution(CASE)[0]
        assert owner and stored_pin(store, pins["claim"]) in material_delivered(tx, CASE, owner)
        assert not delivery_receipt(tx, CASE, owner, "E1")
    assert rows(store) == [
        dict(done, refs=["E2"]), item("B", "Peer", note=done["note"], refs=["E2"]),
        item("B", "Return", "UNRESOLVED", refs=[], note="Peer data expired."),
    ]
