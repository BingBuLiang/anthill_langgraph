"""Offline domain callbacks and the installed DSH deferContext bridge."""

import json
import os
from hashlib import sha256
from pathlib import Path

import pytest
from test_harness_topology import CASE, MASTER, SCOPING, VRRP, Offline, run
from test_hva_runtime import hypotheses

from anthill.host.bash import Worker
from anthill.host.harness import HarnessTools
from anthill.infrastructure.agent_backends.harness import HarnessBackend


async def execute(self, command, timeout_ms, store):
    output = "" if command.startswith("grep") else "same output"
    return dict(output=output, exit_code=0 if output else 1, truncated=False,
                timed_out=False, snapshot_id="test", stdout=sha256(output.encode()).hexdigest(),
                stderr=sha256(b"").hexdigest(), nonempty=bool(output), duration_ms=1,
                signal=None, aborted=False)


def bash(command):
    return "bash", dict(command=command, purpose="Inspect observations.")


@pytest.fixture
def captured(monkeypatch):
    captured = []
    invoke = HarnessTools.invoke

    async def capture(tools, calls, ordinal, wire):
        result = await invoke(tools, calls, ordinal, wire)
        captured.append((tools.reminder, result))
        return result

    monkeypatch.setattr(HarnessTools, "invoke", capture)
    return captured


@pytest.mark.parametrize("mode", ["assist", "shadow", "off"])
async def test_empty_bash_and_stall_budget(tmp_path, monkeypatch, mode, captured):
    monkeypatch.setattr(Worker, "run", execute)
    store, _ = await run(tmp_path, {"EXAMPLE": {VRRP: MASTER}},
                         [bash("grep a")] * 3, pos_wink=mode)
    with store.transaction(write=False) as tx:
        marks = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "pos_wink"]
    assert len(captured) == 3
    assert len(marks) == (0 if mode == "off" else 3)
    assert captured[0][0] is None and captured[2][0] is None
    stall = captured[2][1]["stall_feedback"]
    assert stall["remaining_corrections"] == 12
    if mode == "assist":
        assert "no output" in captured[1][0] and "no output" in stall["guidance"]
        assert marks[1]["trigger"] == "short_repeat"
    else:
        assert captured[1][0] is None and "No new results" in stall["guidance"]
        if mode == "shadow":
            assert marks[1]["suppressed"] == "SHADOW_ONLY"


async def sdk_replay(tmp_path, monkeypatch, steps):
    binary = Path(os.getenv("DSH_BIN", ".workspace/bin/dsh"))
    if not binary.exists():
        pytest.skip("requires local DSH CLI")
    requests = []
    steps = iter(steps)

    def provider(role, body):
        requests.append(body["messages"])
        return next(steps)

    async def session(self, tools, prompt, charge):
        with HarnessBackend(binary, provider) as sdk:
            await sdk.run_session(tools, prompt, charge)
        raise TimeoutError

    monkeypatch.setattr(Offline, "run_session", session)
    store, _ = await run(tmp_path, {"EXAMPLE": {VRRP: MASTER}}, [], pos_wink="assist")
    return requests, store


async def test_sdk_wink_on_wire_for_equivalent_bash_batches(tmp_path, monkeypatch):
    monkeypatch.setattr(Worker, "run", execute)
    requests, store = await sdk_replay(tmp_path, monkeypatch, [
        [bash("cat a"), bash("cat b")], [bash("head a"), bash("head b")],
        bash("grep missing"), "done",
    ])
    assert len(requests) == 4
    assert "Repeated checks" not in json.dumps(requests[1])
    assert json.dumps(requests[2]).count("Repeated checks") == 1
    with store.transaction(write=False) as tx:
        events = list(tx.diagnosis_events(CASE))
    assert len([e for e in events if e["kind"] == "pos_wink"]) == 3
    assert sum(bool(e.get("pos_wink_delivered")) for e in events) == 1


async def test_sdk_save_repair_and_delivery(tmp_path, monkeypatch):
    save = ("save_diagnosis", dict(kind="CONCLUDE", hypothesis="H1@1",
                                   summary="Failure. <locations>EXAMPLE</locations>"))
    steps = [hypotheses(1), *([save] * 5), "done"]
    requests, store = await sdk_replay(tmp_path, monkeypatch, steps)
    assert len(requests) == 7
    hint = "nonempty top-level locations array alongside summary"
    assert hint in json.dumps(requests[-1])
    with store.transaction(write=False) as tx:
        events = list(tx.diagnosis_events(CASE))
    assert any(e.get("channel") == "stall_feedback" for e in events)
    assert any(e.get("pos_wink_delivered") for e in events)


async def test_repeated_registration_then_fresh_evidence(tmp_path, captured):
    def record(line):
        return "record_evidence", dict(path="EXAMPLE/display_vrrp_verbose.txt",
                                       line_ranges=[[line, line]])

    store, _ = await run(tmp_path, {"EXAMPLE": {VRRP: MASTER}},
                         [record(1)] * 3 + [record(2)], pos_wink="assist")
    reminders = [text for text, _ in captured]
    assert reminders[:2] == [None, None]
    assert "registrations" in reminders[2] and reminders[3] is None
    with store.transaction(write=False) as tx:
        marks = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "pos_wink"]
    assert marks[2]["trigger"] == "repeated_unchanged_evidence"
    assert marks[3]["last_sample"] == "CONFIRMED_PROGRESS"


async def test_scoping_correction_and_forced_handoff_take_priority(tmp_path, monkeypatch, captured):
    monkeypatch.setattr(Worker, "run", execute)
    await run(tmp_path, {"EXAMPLE": {VRRP: MASTER}}, [bash("grep a")] * 15,
              pos_wink="assist", root=SCOPING)
    assert captured[1][0] and all(not reminder for reminder, _ in captured[2:])
    assert captured[2][1]["stall_feedback"]["reason_code"] == "SCOPING_STALLED"
    assert captured[-1][1]["handoff"]["attempt"] == 1


@pytest.mark.skipif(not os.getenv("TEST_NATIVE_BASH"), reason="requires isolated Docker image")
async def test_sdk_with_isolated_bash_worker(monkeypatch):
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(dir=Path.home()) as directory:
        requests, store = await sdk_replay(Path(directory), monkeypatch, [
            bash("printf same"), bash("echo -n same"), bash("printf different"), "done",
        ])
        assert len(requests) == 4
        assert "Repeated checks" in json.dumps(requests[2][-1])
        with store.transaction(write=False) as tx:
            events = list(tx.diagnosis_events(CASE))
        marks = [e for e in events if e["kind"] == "pos_wink"]
        assert marks[1]["trigger"] == "short_repeat"
        assert not marks[2]["candidate"]
        assert any(e.get("pos_wink_delivered") for e in events)


async def test_verifier_read_requires_personal_delivery(tmp_path, captured):
    from test_harness_topology import GDA, HVA

    actions = {
        GDA: [
            ("record_evidence", {"path": "EXAMPLE/display_vrrp_verbose.txt",
                                 "line_ranges": [[1, 2]]}),
            hypotheses(1),
            ("request", dict(receiver=HVA, hypothesis="H1@1")),
        ],
        HVA: [("read_evidence", dict(evidence_id="E1"))] * 3,
    }
    await run(tmp_path, {"EXAMPLE": {VRRP: MASTER}}, actions, pos_wink="assist")
    assert len(captured) == 6
    assert all(not text for text, _ in captured[:-1])
    assert "Review E1" in captured[-1][0]
    assert "Vlanif20" not in captured[-1][0]
