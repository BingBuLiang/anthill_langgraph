"""Offline wire observations and controlled journal counterexamples for WS-01/02."""

from typing import Any

import httpx
import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_evidence_lifecycle import SCOPING, select
from test_provider_capacity import LIMIT
from test_runtime_evaluation import CASE, GDA, WAIT

from anthill.context.working_set_facts import (
    Indeterminate,
    action_events,
    read_attempts,
    read_event,
    reconstruct,
)
from anthill.host.budget import BudgetResource
from anthill.host.history import record_reply
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from tests.archive_fixture import archive_case


async def test_capacity_retry_wire(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "wire.db")
    captured = []

    def respond(ctx):
        view = ctx["projection"]
        if ctx["capability"] == SCOPING:
            if not view["feedback"]:
                return [read("ip addr")]
            if view["feedback"][0]["name"] == "read_cli":
                return [select([1, 1])]
            return [("handoff", {"receiver": GDA, "references": ["E1"]})]
        captured.append(view["observation_summary"]["EXAMPLE"][0].get("visible_ranges", []))
        if len(captured) == 1:
            return httpx.Response(400, json={"error": LIMIT})
        return [WAIT]

    await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "x" * 2000}}, root=SCOPING,
        quotas={BudgetResource.MODEL_RAW_BYTES: 5100, BudgetResource.NETWORK_READ: 1},
    )
    assert captured[:2] == [[[0, 2000]], []]
    with store.transaction(write=False) as tx:
        actor = tx.execution(CASE)[0]
        journal: tuple[dict[str, Any], ...] = tx.diagnosis_events(CASE)
        first, retry = [e["payload"] for e in journal if e["kind"] == "provider_request"
                        and e["payload"]["actor"] == actor][:2]
        turn = first["turn"]
        assert retry["turn"] == turn and retry["attempt"] > first["attempt"]
        assert first["presentation"]["resident"] and not retry["presentation"]["resident"]
        response = next(e["payload"] for e in journal if e["kind"] == "provider_response"
                        and e["payload"]["turn"] == turn)
        assert response["wire_sha256"] == retry["wire_sha256"]
        assert tx.turn(CASE, turn)[1] is not None
        attempt = next(a for a in read_attempts(tx, CASE, actor) if a.turn == turn)
        assert attempt.completed and not attempt.actual


@pytest.mark.parametrize(("attempts", "actual", "starts", "failed"), [
    ([("AB", "A", True)], "A", {"A": 1}, ""),
    ([("B", "B", False), ("A", "A", True)], "A", {"A": 1}, "B"),
    ([("A", "A", True)] * 2, "A", {"A": 1}, ""),
    ([("A", "A", True), ("", "", True), ("A", "A", True)], "A", {"A": 3}, ""),
    ([("A", "A", True), ("", "", False)], "A", {"A": 1}, ""),
])
def test_attempt_history(tmp_path, attempts, actual, starts, failed):
    """Control the provider trace, including empty inputs without material receipts."""
    store = SQLiteDomainStore(tmp_path / "history.db")
    record, _, _, actor, _ = archive_case(store)
    case = record("O1", data=b"a").case_id
    record("O2", data=b"b")
    ids = {"A": "O1", "B": "O2"}

    def manifest(keys):
        return {"resident": [[ids[k], "stdout", 0, 1, f"window:{ids[k]}:0:1"] for k in keys]}

    with store.transaction() as tx:
        for index, (initial, sent, valid) in enumerate(attempts):
            turn = f"turn-{index}"
            tx.claim_turn(case, actor, turn)
            tx.record(case, kind="invoked", actor=actor, turn=turn,
                      basis={"presentation": manifest(initial)})
            binding = {}
            for number, keys in enumerate([initial] if initial == sent else [initial, sent], 1):
                binding = dict(actor=actor, turn=turn, attempt=number,
                               wire_sha256=f"{turn}-{number}")
                tx.record(case, kind="provider_request",
                          payload=dict(binding, presentation=manifest(keys)))
                if keys != sent:
                    tx.record(case, kind="provider_failure", payload=binding)
                    tx.record(case, kind="retry", turn=turn, actor=actor, attempt=number + 1)
            tx.record(case, kind="provider_response", payload=binding)
            if sent:
                pins = [r[-1] for r in manifest(sent)["resident"]]
                tx.record(case, kind="material_delivered", actor=actor, turn=turn,
                          refs=pins, raw_spans=pins)
            if valid:
                record_reply(tx, case, actor, turn, {"role": "assistant", "content": "ok"})
            else:
                tx.record(case, kind="model_failure", actor=actor, turn=turn)
            tx.end_turn(case, turn)

    with store.transaction(write=False) as tx:
        journal: tuple[dict[str, Any], ...] = tx.diagnosis_events(case)
        paired = [e["payload"] for e in journal if e["kind"] == "provider_response"
                  and tx.turn(case, e["payload"]["turn"])[1] is not None]
        assert len(paired) == sum(valid for _, _, valid in attempts)
        final = next(e["payload"]["presentation"] for e in journal
                     if e["kind"] == "provider_request"
                     and e["payload"]["wire_sha256"] == paired[-1]["wire_sha256"])
        assert final == manifest(actual)
        assert "protected" not in final
        history = read_attempts(tx, case, actor)
        facts = reconstruct((case, actor), history)
        assert facts.t == len(paired) + 1
        assert {s.source.observation_id for s in facts.previous.spans} == {ids[k] for k in actual}
        assert {s.source.observation_id: t for t, r in facts.grace for s in r.spans} == {
            ids[k]: v for k, v in starts.items()
        }
        assert {s.source.observation_id for _, r in facts.pending for s in r.spans} == {
            ids[k] for k in failed
        }


async def test_waiting_owner_and_ten_verifier_turns(tmp_path, monkeypatch):
    from test_hva_runtime import hypotheses, request
    from test_runtime_evaluation import HVA, inconclusive

    store = SQLiteDomainStore(tmp_path / "actors.db")
    counts = {GDA: 0, HVA: 0}
    owner_snapshots = []
    commands = [f"show version {n}" for n in range(9)]

    def respond(ctx):
        role = ctx["capability"]
        counts[role] += 1
        n = counts[role]
        if role == HVA:
            with store.transaction(write=False) as tx:
                owner = tx.execution(CASE)[0]
                assert owner is not None
                owner_snapshots.append(reconstruct((CASE, owner), read_attempts(tx, CASE, owner)))
            if n == 10:
                return [inconclusive(ctx["inbound"][0], "Need more observations."), WAIT]
            return [read(commands[n - 1])]
        if n == 1:
            return [hypotheses(1)]
        if n == 2:
            return [request("H1", "Check the path."), WAIT]
        return [WAIT]

    await run_captures(store, monkeypatch, respond,
                       {"EXAMPLE": {cmd: f"result {cmd}" for cmd in commands}},
                       quotas={BudgetResource.NETWORK_READ: 10})
    assert len(owner_snapshots) == 10 and len(set(owner_snapshots)) == 1
    assert owner_snapshots[0].t == 3 and not owner_snapshots[0].previous
    with store.transaction(write=False) as tx:
        worker = next(a for a, row in tx.instances(CASE).items() if row["capability"] == HVA)
        history = read_attempts(tx, CASE, worker)
        assert reconstruct((CASE, worker), history).t == 11
        assert not history[0].actual and history[1].actual
        action = tx.actions(CASE, history[0].turn)[0]
        first = read_event(CASE, action, history[0].actual, meaningful=True)
        assert first is not None and first.load == history[1].actual
        assert first.identity in history[1].included
        reads = tuple(action_events(tx, CASE, worker, history))
        assert len(reads) == 9 and reads[0] == first
        assert not reconstruct((CASE, worker), history, reads).pending
        owner = tx.execution(CASE)[0]
        inputs = read_attempts(tx, CASE, owner)
        events = tuple(action_events(tx, CASE, owner, inputs))
        assert [e.kind for e in events] == ["create", "delegate"]


async def test_unpaired_invocation_is_not_a_first_round(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "unpaired.db")
    record, call, _, actor, _ = archive_case(store)
    case = record().case_id
    await call(byte_range=[0, 4])
    with store.transaction(write=False) as tx, pytest.raises(Indeterminate, match="Unpaired"):
        journal = [row for row in tx.diagnosis_events(case) if row["kind"] != "provider_response"]
        monkeypatch.setattr(type(tx), "diagnosis_events", lambda self, cid: journal)
        read_attempts(tx, case, actor)


async def test_successful_wire_requires_its_material_receipt(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "unconfirmed.db")
    record, call, context, actor, _ = archive_case(store)
    case = record().case_id
    await call(byte_range=[0, 4])
    await call("query_topology", presented=context())
    with store.transaction(write=False) as tx:
        assert read_attempts(tx, case, actor)[-1].actual
        journal = [row for row in tx.diagnosis_events(case) if row["kind"] != "material_delivered"]
        monkeypatch.setattr(type(tx), "diagnosis_events", lambda self, cid: journal)
        with pytest.raises(Indeterminate, match="Unconfirmed resident coverage"):
            read_attempts(tx, case, actor)


async def test_formal_assignment_and_disclosed_report(tmp_path, monkeypatch):
    from test_hva_runtime import request
    from test_runtime_evaluation import HVA, RECORD_SAMPLE, append_observation, diagnose

    from anthill.context.working_set_facts import communication_roots

    store = SQLiteDomainStore(tmp_path / "messages.db")
    owner_steps = iter([
        [RECORD_SAMPLE],
        [("record_hypotheses", {"hypotheses": [{"mechanism": "Path is blocked.",
                                               "sources": ["E1"], "fault_targets": ["EXAMPLE"]}]})],
        [request("H1", "Check this path."), WAIT],
    ])
    assignments, reports = [], []

    def respond(ctx):
        actor = ctx["instance_handle"]
        worker = ctx["capability"] == HVA
        if not worker and not ctx["projection"]["feedback"] and not ctx["events"]:
            append_observation(store)
        with store.transaction(write=False) as tx:
            history = read_attempts(tx, CASE, actor)
            ids = {e["message"]["message_id"] for e in ctx["events"] if "message" in e}
            assert not list(communication_roots(tx, CASE, actor, set(), set(), history))
            roots = list(communication_roots(tx, CASE, actor, ids | set(ctx["inbound"]),
                                             set(), history))
        if worker:
            assignments.extend(roots)
            if len(assignments) == 1:
                return [("record_claims", {"claims": [{"statement": "Path is open.",
                                                       "sources": ["E1"]}]})]
            return [("report", {"request_id": ctx["inbound"][0], "references": ["C1"],
                                "coverage": "PARTIAL", "verdict": "REFUTED",
                                "reason": "Observed path is open."}), WAIT]
        reports.extend(roots)
        return next(owner_steps, [WAIT])

    await diagnose(store, monkeypatch, respond)
    initial, ongoing = assignments
    assert initial.ranges == initial.load and initial.load
    assert ongoing.ranges == initial.ranges and not ongoing.load
    [conflict] = reports
    assert conflict.kind == "conflict" and conflict.load == initial.ranges and not conflict.gap
