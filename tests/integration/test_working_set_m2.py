"""Real Host/SQLite/SDK probes. No synthetic working set facts or recorded Case."""

import json
import subprocess
import sys
from dataclasses import asdict, replace
from typing import Any

import httpx
import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_provider_capacity import LIMIT
from test_runtime_evaluation import CASE, WAIT

from anthill.context.checkpoint import checkpoint
from anthill.context.material_ranges import Ranges
from anthill.context.working_set import K, select
from anthill.context.working_set_facts import read_attempts, request_access, request_facts
from anthill.evidence.raw_outputs import RawOutputError, RawOutputStore
from anthill.host import loop, runtime
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def observe(monkeypatch, probe):
    """Observe the same admitted message batch, transaction and real Host permissions."""
    original = loop.load_context

    def load(tx, case, actor, roles, authorize, resolve, project):
        def inspect(tx, case, actor, history, *, events):
            facts = request_facts(tx, case, actor, events)
            access = request_access(tx, facts, roles, authorize)
            def render():
                return project(tx, case, actor, history, events=events)

            probe(tx, facts, access, roles, authorize, render)
            return render()

        return original(tx, case, actor, roles, authorize, resolve, inspect)

    monkeypatch.setattr(loop, "load_context", load)


async def test_protection_tracks_recovery_path_at_selection(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "availability.db")
    snapshots, protections = [], []

    def probe(tx, facts, access, roles, authorize, render):
        choice = select(facts, K, access)
        snapshots.append((facts, choice, access))
        if facts.t not in (3, 6):
            return
        assert access.recoverable == facts.previous and facts.previous
        assert bool(choice.protected_before) == (facts.t == 3)
        original = render()
        before = checkpoint(tx, *facts.scope)
        journal = tx.diagnosis_events(CASE)

        def unavailable(*args):
            raise RawOutputError("OBSERVATION_ARCHIVE_UNREADABLE")

        # Fail only the exact restore path's availability check. The independent
        # native-history read still verifies the bytes against the capture digest.
        with monkeypatch.context() as fault:
            fault.setattr(RawOutputStore, "archive_stamp", unavailable)
            restricted = request_access(tx, facts, roles, authorize)
            alternate = select(facts, K, restricted)
            changed = render()
            manifest = changed["source_revision"]["presentation"]
            assert manifest["ws_protected_before"]
            if facts.t == 3:
                # G and G+P yield identical manifests but have different eligibility at SCP 6.
                from anthill.context.working_set import capacity_ranges

                assert changed == original
                assert alternate.protected_before == choice.protected_before
                assert alternate.protection_reasons != choice.protection_reasons
                assert capacity_ranges(choice, access)[1] == facts.previous
                assert not capacity_ranges(alternate, restricted)[1]
                return
            assert original["source_revision"]["presentation"]["ws_protected_before"] == []
            manifest["ws_protected_before"] = []
            assert changed == original
            protections.extend([choice.protected_before, alternate.protected_before])
            assert alternate.selected_ranges == choice.selected_ranges
            assert alternate.protected_before == facts.previous
            assert checkpoint(tx, *facts.scope) == before
            assert tx.diagnosis_events(CASE) == journal

    observe(monkeypatch, probe)
    steps = iter([[read("ip addr")], *[[query()] for _ in range(5)]])
    submitted = []
    await run_captures(store, monkeypatch, lambda _: next(steps, [WAIT]),
                       {"EXAMPLE": {"ip addr": "resident-mark\n"}}, submitted=submitted)
    assert "resident-mark" in json.dumps(submitted[5])
    facts, choice, access = snapshots[6]
    assert facts.t == 7 and facts.previous and not facts.unknown
    assert not choice.selected_ranges and "resident-mark" not in json.dumps(submitted[6])
    assert "ws_protected_before" not in json.dumps(submitted)
    # Apply both observed T6 protections to the same T7 background boundary.
    assert [select(replace(facts, protected=p, unknown=Ranges()), K, access).selected_ranges
            for p in protections] == [Ranges(), facts.previous]
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        attempts = read_attempts(tx, *facts.scope)
        assert attempts[5].actual == facts.previous and attempts[5].protection == Ranges()
        assert not list(tx.actor_events(*facts.scope, kinds=("context_checkpoint",)))
        from anthill.context.working_set_facts import Indeterminate

        journal: tuple[dict[str, Any], ...] = tx.diagnosis_events(CASE)
        manifest = next(e["payload"]["presentation"] for e in journal
                        if e["kind"] == "provider_request"
                        and e["payload"]["turn"] == attempts[2].turn)
        monkeypatch.setattr(type(tx), "diagnosis_events", lambda self, case: journal)
        [row] = manifest["ws_protected_before"]
        for i, changed in enumerate(("O99", "bad", "stderr", -1, row[4] + 1)):
            invalid = row.copy()
            invalid[i] = changed
            manifest["ws_protected_before"] = [invalid]
            with pytest.raises(Indeterminate, match="protection|Protection"):
                read_attempts(tx, *facts.scope, require_protection=True)
        manifest["ws_protected_before"] = []
        with pytest.raises(Indeterminate, match="changed during retry"):
            read_attempts(tx, *facts.scope, require_protection=True)


@pytest.mark.parametrize("capacity", [False, True])
async def test_attempt_pairing_and_recovery(tmp_path, monkeypatch, capacity):
    from anthill.context import projection, working_set

    choices, checked = [], []
    validate = projection.validate_candidate

    def select_once(*args, **kwargs):
        choices.append(select(*args, **kwargs))
        return choices[-1]

    def check(tx, choice, *args, **kwargs):
        assert choice is choices[-1]
        checked.append(choice)
        return validate(tx, choice, *args, **kwargs)

    monkeypatch.setattr(working_set, "select", select_once)
    monkeypatch.setattr(projection, "validate_candidate", check)
    store = SQLiteDomainStore(tmp_path / "retry.db")
    submitted, snapshots = [], []
    raw = "路径xyz\n" * 500
    run = runtime.run_case
    monkeypatch.setattr(loop, "PROVIDER_BACKOFF", (0.001, 0.002))

    def probe(tx, facts, access, roles, authorize, render):
        snapshots.append((facts, select(facts, K, access)))

    observe(monkeypatch, probe)

    def respond(ctx):
        if len(submitted) == 1:
            return [read("ip addr")]
        if len(submitted) == 2:
            if capacity:
                return httpx.Response(400, json={"error": LIMIT})
            return httpx.Response(503)
        if len(submitted) == 3:
            return [query()]
        return [WAIT]

    async def restart(db, case, **options):
        dispatch = loop.dispatch

        def cut(tx, case, turn, ordinal, **kw):
            if len(submitted) == 3:
                raise RuntimeError("interrupt after saved response")
            return dispatch(tx, case, turn, ordinal, **kw)

        with monkeypatch.context() as fault:
            fault.setattr(loop, "dispatch", cut)
            with pytest.raises(RuntimeError, match="interrupt after saved response"):
                await run(db, case, **options)
        with db.transaction(write=False) as tx:
            actor = tx.execution(case)[0]
            assert actor
            before = request_facts(tx, case, actor, [])
            boundary = checkpoint(tx, case, actor)
            assert before.t == 3 and before.previous and not before.events
            assert before.protected == before.previous and not before.unknown
            assert before.grace == ((2, before.previous),)
        # Drop all Python state, including SDK hooks and request-local caches.
        result = subprocess.check_output(
            [sys.executable, "-c", """
import json, sys
from dataclasses import asdict
from pathlib import Path
from anthill.context.checkpoint import checkpoint
from anthill.context.working_set_facts import request_facts
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
path, case, actor = sys.argv[1:]
with SQLiteDomainStore(Path(path)).transaction(write=False) as tx:
    print(json.dumps([asdict(request_facts(tx, case, actor, [])), checkpoint(tx, case, actor)],
                     default=sorted))
""", str(db.path), case, actor], text=True,
        )
        assert json.loads(result) == json.loads(json.dumps([asdict(before), boundary],
                                                           default=sorted))
        restored = SQLiteDomainStore(db.path)
        with restored.transaction(write=False) as tx:
            assert request_facts(tx, case, actor, []) == before
            assert checkpoint(tx, case, actor) == boundary
        return await run(restored, case, **options | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)
    await run_captures(store, monkeypatch, respond, {"EXAMPLE": {"ip addr": raw}},
                       submitted=submitted)
    tried, actual = [next(json.loads(m["content"])["result"]["text"].encode()
                          for m in wire["messages"] if m["role"] == "tool")
                     for wire in submitted[1:3]]
    assert tried == raw.encode() and tried.startswith(actual)
    assert (tried != actual) == capacity
    assert len(actual) == (2500 if capacity else 5000)
    facts, choice = snapshots[2]
    assert facts.t == 3 and facts.previous.spans[0].end == len(actual)
    assert choice.pending_delivery == snapshots[1][1].pending_delivery - facts.previous
    assert bool(choice.pending_delivery) == capacity
    with store.transaction(write=False) as tx:
        actor = facts.scope[1]
        attempts = read_attempts(tx, CASE, actor)
        turn = attempts[1].turn
        assert attempts[1].actual == facts.previous
        journal: tuple[dict[str, Any], ...] = tx.diagnosis_events(CASE)
        assert len(choices) == sum(e["kind"] == "invoked" for e in journal)
        assert sum(c is choices[1] for c in checked) >= (4 if capacity else 3)
        payloads = [(e["kind"], e["payload"]) for e in journal
                    if isinstance(e.get("payload"), dict) and e["payload"].get("turn") == turn]
        first, final = [r for kind, r in payloads if kind == "provider_request"]
        [response] = [r for kind, r in payloads if kind == "provider_response"]
        assert response["attempt"] == final["attempt"] == 2
        assert response["wire_sha256"] == final["wire_sha256"]
        assert first["presentation"]["resident"][0][3] == len(tried)
        assert final["presentation"]["resident"][0][3] == len(actual)
        [receipt] = [r for _, r in tx.actor_events(CASE, actor, kinds=("material_delivered",))
                     if r["turn"] == turn]
        assert receipt["raw_spans"] == [f"window:O1:0:{len(actual)}"]
        if capacity:
            initial = tx.invocation(CASE, turn)["basis"]["presentation"]
            assert initial["resident"][0][3] > len(actual)
            [gap] = final["presentation"]["outstanding"]
            assert gap["byte_range"] == [len(actual), len(tried)]


async def test_truncation_does_not_consume_delivery_or_advance(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "truncated.db")
    snapshots, submitted = [], []

    def probe(tx, facts, access, roles, authorize, render):
        snapshots.append((facts, select(facts, K, access)))

    def truncate(ctx, payload):
        if len(submitted) == 2:
            payload["choices"][0].update(finish_reason="length")

    observe(monkeypatch, probe)
    steps = iter([[read("ip addr")], [query()], [query()]])
    await run_captures(store, monkeypatch, lambda _: next(steps, [WAIT]),
                       {"EXAMPLE": {"ip addr": "pending-raw\n"}}, submitted=submitted,
                       wire_reply=truncate)
    first, retry, after = snapshots[1:4]
    assert first[0].t == retry[0].t == 2 and after[0].t == 3
    [failed] = retry[0].failed
    assert failed.actual == first[1].pending_delivery == retry[1].pending_delivery
    assert failed.actual and not retry[0].previous and not retry[0].grace
    assert after[0].previous == failed.actual and not after[1].pending_delivery
    assert retry[0].events == first[0].events and not after[0].events


@pytest.mark.parametrize("alternate", [False, True])
async def test_periodic_restores_exhaust_no_progress_interval(tmp_path, monkeypatch, alternate):
    """Alternating cached captures share one finite investigation interval."""
    store = SQLiteDomainStore(tmp_path / "cycle.db")
    submitted = []
    devices = ["EXAMPLE", "SECOND"] if alternate else ["EXAMPLE"]
    captures = {device: {"ip addr": f"raw-mark-{i}\n"} for i, device in enumerate(devices)}
    snapshots = []

    def probe(tx, facts, access, roles, authorize, render):
        snapshots.append(facts)

    observe(monkeypatch, probe)

    def count(messages, tools):
        n = len(submitted)
        if 2 <= n and n % 2 == 0:
            i = (n // 2 - 1) % len(devices)
            if f"raw-mark-{i}" in str(messages):
                return 8192
        return 100

    def respond(ctx):
        n = len(submitted)
        if n == 1:
            return [read("ip addr", device) for device in devices]
        assert n <= 2 + loop.NO_PROGRESS_LIMIT
        if n % 2:
            return [read("ip addr", devices[(n // 2 - 1) % len(devices)])]
        return [query()]

    _, contexts, reads = await run_captures(
        store, monkeypatch, respond, captures, submitted=submitted,
        provider_options={"provider_input_token_count": count},
    )
    assert len(reads) == len(devices)
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        turns = [e for e in log if e["kind"] == "invoked"]
        attempts = read_attempts(tx, CASE, turns[0]["actor"], require_protection=True)
    assert len(turns) == len(attempts) == 2 + loop.NO_PROGRESS_LIMIT
    assert [t.get("no_progress_rounds", 0) for t in turns[2:]] == list(range(8))
    assert [c["stall_feedback"]["remaining_corrections"] for c in contexts[-3:]] == [3, 2, 1]
    assert log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
    for t in range(3, len(turns), 2):
        i = (t // 2 - 1) % len(devices)
        assert f"raw-mark-{i}" not in str(submitted[t - 1])
        assert f"raw-mark-{i}" in str(submitted[t])
        recovered = attempts[t].actual - attempts[t - 1].actual
        assert [(r.source.observation_id, r.start, r.end) for r in recovered.spans] == [
            (f"O{i + 1}", 0 if alternate and t > 3 else 9, 11),
        ]
        assert attempts[t].completed and not (recovered - attempts[1].actual)
        if t + 1 < len(turns):
            assert any(start == t + 1 for start, _ in snapshots[t + 1].grace)


async def resume_clone(path):
    """Run the actual application's recovery entry point with the same offline inventory."""
    from test_runtime_evaluation import VerificationCaseApplication, diagnose

    async def recover(app, command):
        return await app.recover_diagnosis(command.case_id)

    submitted = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(VerificationCaseApplication, "start", recover)
        await diagnose(SQLiteDomainStore(path), patch, lambda _: [WAIT], submitted=submitted)
    return submitted


@pytest.mark.parametrize("boundary,unavailable", [(2, False), (6, False), (6, True)])
async def test_process_resume_matches_continuous_wire(tmp_path, monkeypatch, boundary, unavailable):
    import shutil
    import sqlite3

    from test_runtime_evaluation import append_observation, diagnose

    store = SQLiteDomainStore(tmp_path / "continuous.db")
    clone = tmp_path / "resume.db"
    dispatch = loop.dispatch
    submitted = []

    if unavailable:
        stamp = RawOutputStore.archive_stamp

        def fail_at_six(*args, **kwargs):
            if len(submitted) == 5:
                raise RawOutputError("OBSERVATION_ARCHIVE_UNREADABLE")
            return stamp(*args, **kwargs)

        monkeypatch.setattr(RawOutputStore, "archive_stamp", fail_at_six)

    def fork(tx, case, turn, ordinal, **kwargs):
        if len(submitted) == boundary and not clone.exists():
            # Snapshot the last committed reply before its first tool runs.
            with sqlite3.connect(store.path) as source, sqlite3.connect(clone) as target:
                source.backup(target)
            shutil.copytree(str(store.path) + ".raw_outputs", str(clone) + ".raw_outputs")
        return dispatch(tx, case, turn, ordinal, **kwargs)

    def respond(ctx):
        if len(submitted) == 1:
            append_observation(store, data=b"resume-marker\n" * 400)
            return [("read_observation", {"purpose": "Verify output.", "observation": "O1"}), query(), query()]
        return [query()] if len(submitted) <= boundary else [WAIT]

    def count(messages, tools):
        if boundary == 2 and len(submitted) == 1 and str(messages).count("resume-marker") > 200:
            return 8192
        if boundary == 6 and len(submitted) == 3 and "history_index" not in messages[-1]["content"]:
            return 1900
        return 100

    monkeypatch.setattr(loop, "dispatch", fork)
    await diagnose(store, monkeypatch, respond, submitted=submitted,
                   provider_options={"provider_input_token_count": count})
    assert clone.exists()
    raw = subprocess.check_output([sys.executable, "-c", """
import asyncio, json, sys
from pathlib import Path
sys.path.insert(0, "tests/integration")
from test_working_set_m2 import resume_clone
print(json.dumps(asyncio.run(resume_clone(Path(sys.argv[1])))))
""", str(clone)], text=True)
    resumed = json.loads(raw)
    assert resumed and len(resumed) == len(submitted) - boundary
    assert resumed[0] == submitted[boundary]
    assert ("resume-marker" in str(resumed[0])) == (boundary == 2 or unavailable)

    def summary(path):
        with SQLiteDomainStore(path).transaction(write=False) as tx:
            actor = tx.execution(CASE)[0]
            attempts = read_attempts(tx, CASE, actor, require_protection=True)
            facts = request_facts(tx, CASE, actor, [])
            state = checkpoint(tx, CASE, actor)
            if boundary == 6:
                assert state["folded"] and bool(attempts[5].protection) == unavailable
            else:
                assert attempts[1].actual != attempts[2].actual
            return ([(a.actual, a.protection, a.completed) for a in attempts],
                    facts.t, facts.grace, facts.protected, facts.pending, facts.events, state)

    assert summary(clone) == summary(store.path)


@pytest.mark.parametrize("restore", [False, True])
async def test_background_boundary_without_capacity_pressure(tmp_path, monkeypatch, restore):
    """WS-18 control. Only an explicit read can bring back the retired window."""
    store = SQLiteDomainStore(tmp_path / "background.db")
    submitted = []
    data = "route-marker\n"
    requests = {7, 13, 19} if restore else set()

    def respond(ctx):
        n = len(submitted)
        if n == 1:
            return [read("ip addr")]
        if n in requests:
            return [("read_observation", {"purpose": "Verify output.", "observation": "O1", "lines": [1, 1]})]
        assert n <= 2 + loop.NO_PROGRESS_LIMIT
        return [query()]

    _, contexts, reads = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": data}}, submitted=submitted,
    )
    assert reads == [("EXAMPLE", "ip addr")]
    with store.transaction(write=False) as tx:
        actor = tx.execution(CASE)[0]
        attempts = read_attempts(tx, CASE, actor, require_protection=True)
        log = tx.diagnosis_events(CASE)
        turns = [event for event in log if event["kind"] == "invoked"]
        assert len(attempts) == len(submitted) == len(turns)
        assert not any(e["kind"] == "context_blocked" for e in log)
        starts = [2, *(n + 1 for n in sorted(requests))]
        for n, attempt in enumerate(attempts, 1):
            resident = any(start <= n < start + 5 for start in starts)
            assert bool(attempt.actual) == resident
            assert str(submitted[n - 1]).count("route-marker") == int(resident)
        if restore:
            assert turns[6]["no_progress_rounds"] == 4
            assert turns[7]["no_progress_rounds"] == 5
            assert attempts[7].actual == attempts[1].actual and attempts[7].completed
            [span] = attempts[7].actual.spans
            assert (span.source.observation_id, span.start, span.end) == ("O1", 0, len(data))
        assert len(attempts) == 2 + loop.NO_PROGRESS_LIMIT
        assert [t.get("no_progress_rounds", 0) for t in turns[2:]] == list(range(8))
        assert [c["stall_feedback"]["remaining_corrections"] for c in contexts[-3:]] == [3, 2, 1]
        assert log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
