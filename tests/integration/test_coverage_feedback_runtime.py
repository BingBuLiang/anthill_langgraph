"""Closure checks for suspended readers, with real archived material and SQLite."""

import hashlib

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_runtime_evaluation import CASE, HVA, WAIT, inconclusive
from test_runtime_p2a import ABSTAIN

from anthill.entrypoints.application import VerificationCaseApplication
from anthill.host import coverage
from anthill.host.coverage import _pending_config
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

CONFIG = "display current-configuration"
STATE = "display version"
FINISH = ("finish_diagnosis", {"results": ["R1"]})


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["state", "config", "segments", "corrupt", "recover"])
async def test_suspended_read(tmp_path, monkeypatch, mode):
    store = SQLiteDomainStore(tmp_path / "closure.db")
    command = STATE if mode in {"state", "recover"} else CONFIG
    original = coverage._pending_source
    if mode == "corrupt":
        def corrupt(tx, case, event, devices, delivered):
            return original(tx, case, dict(event, runtime_facts={}), devices, delivered)

        monkeypatch.setattr(coverage, "_pending_source", corrupt)
    if mode == "recover":
        class Interrupted(BaseException):
            pass

        def interrupt(*args):
            raise Interrupted

        start = VerificationCaseApplication.start

        async def restart(app, command):
            # Keep the offline deployment identical across both connections.
            network = await app._environment.connect()

            async def connect(self):
                return network

            monkeypatch.setattr(type(app._environment), "connect", connect)
            with pytest.raises(Interrupted):
                await start(app, command)
            monkeypatch.setattr(coverage, "_pending_source", original)
            return await app.recover_diagnosis(CASE)

        monkeypatch.setattr(coverage, "_pending_source", interrupt)
        monkeypatch.setattr(VerificationCaseApplication, "start", restart)
    hypothesis = ("update_hypothesis", {"hypotheses": [{"mechanism": "A local fault blocks forwarding."}]})
    request = ("request", {"receiver": "HVA", "hypothesis": "H1", "instruction": "Check device."})
    ledger = ("update_ledger", {"updates": [{"device": "EXAMPLE", "status": "PENDING"}]})
    steps = iter([[hypothesis], [ABSTAIN], [request, WAIT], [FINISH]])
    denials = []

    def respond(ctx):
        if ctx["capability"] == HVA:
            action = read(command) if mode != "segments" else (
                "read_observation", {"observation_id": "O1", "line_range": [[1, 1], [3, 3]]},
            )
            return [action, inconclusive("Q1", "Need more evidence."), WAIT]
        step = next(steps, None)
        if step == [hypothesis] and mode in {"config", "segments"}:
            return [hypothesis, ledger] + ([read(CONFIG)] if mode == "segments" else [])
        if step:
            return step
        [denial] = ctx["projection"]["feedback"]
        expected = "failed internally" if mode == "corrupt" else "pending configuration feedback on EXAMPLE"
        assert not denials and expected in denial["message"], denial
        denials.append(denial)
        if mode == "corrupt":
            monkeypatch.setattr(coverage, "_pending_source", original)
            return [FINISH]
        return [WAIT]

    result, _, reads = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {command: "first\nsecond\nthird\n"}},
        max_concurrent_model_calls=1,
    )
    assert reads == [("EXAMPLE", command)]
    with SQLiteDomainStore(store.path).transaction() as tx:
        events = tx.diagnosis_events(CASE)
        finishes = [e for e in events if e.get("name") == "finish_diagnosis"]
        if mode == "corrupt":
            finish, retry = finishes
            assert denials and retry["feedback"]["status"] == "ACCEPTED"
            assert finish["reason_code"] == "TOOL_ERROR"
            assert "failed internally" in finish["feedback"]["message"]
            return
        [finish] = finishes
        if command == STATE:
            assert finish["feedback"]["status"] == "ACCEPTED"
            if mode == "state":
                assert result.status == "ABSTAINED"
            return
        assert finish["reason_code"] == "INVESTIGATION_PENDING"
        assert "pending configuration feedback on EXAMPLE" in finish["feedback"]["message"]
        action = next(e for e in events if e["kind"] == "action"
                      and e.get("name") in {"read_cli", "read_observation"}
                      and e["actor"] != finish["actor"])
        facts = action["runtime_facts"]
        pins = [s["material_ref"] for s in facts.get("segments", [facts])]
        assert len(pins) == (2 if mode == "segments" else 1)
        reader = action["actor"]
        instances = tx.instances(CASE)
        instances[reader]["status"] = "SUSPENDED"

        def pending(event, delivered):
            receipt = dict(kind="material_delivered", actor=reader, raw_spans=delivered,
                           origins=[[action["turn"], action["ordinal"], pin] for pin in delivered])
            return _pending_config(tx, tx.get(CASE), finish["actor"], instances,
                                   [event, receipt], {"EXAMPLE"})

        assert pending(action, pins[:-1])
        assert pending(action, pins) is None
        if mode == "config":
            source = tx.observation(CASE, facts["observation_id"])
            legacy = dict(action)
            legacy["result"] = {**legacy.pop("feedback"), **legacy.pop("runtime_facts"),
                                "raw_delivery": "ATTACHED",
                                "_source_digest": hashlib.sha256(source.model_dump_json().encode()).hexdigest()}
            assert pending(legacy, [])
            assert pending(legacy, pins) is None
        with pytest.raises(RuntimeError, match="Unverified configuration source"):
            pending(dict(action, runtime_facts={**facts, "_archive_digest": "changed"}), [])
        with pytest.raises(RuntimeError, match="Unbound read feedback"):
            pending(dict(action, runtime_facts={}), [])
