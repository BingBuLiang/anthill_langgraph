"""Exercise stable verifier binding through the production Host and offline SDK."""

from collections import Counter

import httpx
import pytest
from test_runtime_evaluation import (
    CASE,
    GDA,
    HVA,
    RECORD_SAMPLE,
    WAIT,
    append_observation,
    diagnose,
    inconclusive,
    proposal,
    stored_pin,
)

from anthill.host import loop, runtime
from anthill.host.history import SCOPING, delivered_messages, formal_reports, material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.tools import recover_cognition


def request(hypothesis, instruction):
    return "request", {"receiver": HVA, "hypothesis": hypothesis, "instruction": instruction}


def hypotheses(count):
    return "update_hypothesis", {
        "hypotheses": [
            {"mechanism": f"Closure blocks path {i}.", "fault_targets": ["EXAMPLE"]}
            for i in range(count)
        ]
    }


async def test_handoff_three_verifiers_revision_and_finish(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "three.db")
    turns, reports, targets = Counter(), {}, []

    def respond(ctx):
        actor, role = ctx["instance_handle"], ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        feedback = ctx["projection"]["feedback"]
        if role == SCOPING:
            return [("handoff", {"receiver": GDA, "references": []})]
        if role == HVA:
            [rid] = ctx["inbound"]
            if rid != "Q4":
                assert n == 1
                return [inconclusive(rid, "More observations required."), WAIT]
            if n == 2:
                assert ctx["events"][0]["message"]["hypothesis"] == targets[-1]
                assert feedback[0]["request_id"] == "Q1"
                return [RECORD_SAMPLE]
            if n == 3:
                return [
                    (
                        "update_claim",
                        {
                            "claims": [
                                {"statement": "The state is closed.", "sources": ["E1"]},
                            ]
                        },
                    )
                ]
            assert n == 4
            return [
                (
                    "report",
                    {
                        "request_id": rid,
                        "references": ["C1"],
                        "verdict": "SUPPORTED",
                        "coverage": "FULL_MECHANISM",
                        "reason": "The observed closure blocks this path.",
                    },
                ),
                WAIT,
            ]
        assert role == GDA
        if n == 1:
            append_observation(store)
            return [hypotheses(3), RECORD_SAMPLE]
        if n == 2:
            targets.extend(item["ref"] for item in feedback[0]["hypotheses"])
            return [request(h, "Verify the path.") for h in ("H1", "H2", "H3")] + [WAIT]
        if n == 3:
            reports.update((e["message"]["request_id"], e["message"]) for e in ctx["events"])
            assert list(reports) == ["Q1", "Q2", "Q3"]
            return [
                (
                    "update_hypothesis",
                    {"hypotheses": [{"ref": targets[0], "mechanism": "Closed input blocks receipt."}]},
                )
            ]
        if n == 4:
            targets.append(feedback[0]["hypotheses"][0]["ref"])
            assert targets[-1] == targets[0].removesuffix("@1") + "@2"
            return [request("H1", "Verify the revised path."), WAIT]
        if n == 5:
            report = ctx["events"][0]["message"]
            assert report["request_id"] == "Q4" and report["sender"] == reports["Q1"]["sender"]
            return [proposal(targets[-1], [report["message_id"]])]
        assert n == 6 and feedback[0]["result"] == "R1", feedback
        return [("finish_diagnosis", {"results": ["R1"]})]

    result, wires = await diagnose(store, monkeypatch, respond, root=SCOPING)
    assert result.status == "COMPLETED"
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        rows = tx.instances(CASE)
        workers = {key: row for key, row in rows.items() if row["capability"] == HVA}
        assert len(rows) == 5 and len(workers) == 3 and tx.handoff_count(CASE) == 1
        assert all(row["status"] == "DONE" for row in rows.values()) and not tx.relations(CASE)
        targets = [stored_pin(store, pin) for pin in targets]
        assert [m["hypothesis"] for m in formal_reports(tx, CASE)] == targets
        assert {row["hypothesis_id"] for row in workers.values()} == {
            p.partition("@")[0] for p in targets
        }
        assert [w["inbound"][0] for w in wires if w["capability"] == HVA] == [
            "Q1",
            "Q2",
            "Q3",
            "Q4",
            "Q4",
            "Q4",
        ]
        for key in workers:
            assert ("E1" in material_delivered(tx, CASE, key)) == (turns[key] == 4)
        assert len(recover_cognition(tx, CASE)["T0"].hypothesis_refs) == 3


@pytest.mark.parametrize("mode", ["reopen", "failure", "cancel", "cancel_tail"])
async def test_queued_intents_and_sibling_progress(tmp_path, monkeypatch, mode):
    store = SQLiteDomainStore(tmp_path / "queue.db")
    if mode == "reopen":
        run = runtime.run_case
        turn = loop._turn

        async def interrupt(store, case, actor, row, *args, **kwargs):
            if row["capability"] == HVA:
                raise RuntimeError("pause before delivery")
            return await turn(store, case, actor, row, *args, **kwargs)

        async def restart(store, case, **kwargs):
            with monkeypatch.context() as fault:
                fault.setattr(loop, "_turn", interrupt)
                with pytest.raises(RuntimeError, match="pause before delivery"):
                    await run(store, case, **kwargs)
            kwargs["recover"] = True
            return await run(SQLiteDomainStore(store.path), case, **kwargs)

        monkeypatch.setattr(runtime, "run_case", restart)
    calls, notices = [], []

    def respond(ctx):
        if ctx["capability"] == HVA:
            [rid] = ctx["inbound"]
            calls.append(rid)
            [msg] = [e["message"] for e in ctx["events"] if "message" in e]
            assert msg["message_id"] == rid
            assert msg["instruction"] == {"Q1": "First", "Q2": "Second", "Q3": "Sibling"}[rid]
            if rid == "Q1" and mode == "failure":
                return httpx.Response(503, json={"error": "offline"})
            return [inconclusive(rid, "No capture."), WAIT]
        notices.extend(ctx["events"])
        if not ctx["projection"]["feedback"] and not notices:
            return [hypotheses(2)]
        feedback = ctx["projection"]["feedback"]
        if feedback and feedback[0]["name"] == "update_hypothesis":
            requests = [
                request("H1", "First"),
                request("H1", "Second"),
                request("H1", "Second"),
                request("H2", "Sibling"),
            ]
            if mode in {"cancel", "cancel_tail"}:
                requests.append(
                    ("cancel_request", {"request_id": "Q1" if mode == "cancel" else "Q2"})
                )
            return requests + [WAIT]
        if ctx["outbound"]:
            return [WAIT]
        if feedback and feedback[0]["name"] == "save_diagnosis":
            return [("finish_diagnosis", {"results": ["R1"]})]
        return [("save_diagnosis", {"kind": "ABSTAIN", "reason": "Insufficient evidence."})]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert result.status == "ABSTAINED"
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        assert [e["reused"] for e in events if e.get("name") == "request"] == [
            False,
            False,
            True,
            False,
        ]
        assert not tx.relations(CASE) and len(tx.instances(CASE)) == 3
        first = tx.message(CASE, "Q1")["receiver"]
        assert first == tx.message(CASE, "Q2")["receiver"] != tx.message(CASE, "Q3")["receiver"]
        assert (
            calls
            == {
                "failure": ["Q1", "Q1", "Q1", "Q3", "Q2"],
                "cancel": ["Q2", "Q3"],
                "cancel_tail": ["Q1", "Q3"],
                "reopen": ["Q1", "Q3", "Q2"],
            }[mode]
        )
        closed = [e for e in events if e["kind"] == "closed"]
        assert sorted(e["request_id"] for e in closed) == ["Q1", "Q2", "Q3"]
        assert len([e for e in notices if "system" in e]) == (1 if mode == "failure" else 0)
        assert [rid for rid, _ in delivered_messages(tx, CASE, first)] == [
            rid for rid in calls if rid != "Q3" and not (mode == "failure" and rid == "Q1")
        ]


async def test_two_verified_results_with_shared_claim(tmp_path, monkeypatch):
    """Exercise the result path beyond the unrelated multi-result prompt assertion."""
    store = SQLiteDomainStore(tmp_path / "joint.db")
    targets, authors = [], []

    def respond(ctx):
        feedback = ctx["projection"]["feedback"]
        if ctx["capability"] == HVA:
            [rid] = ctx["inbound"]
            if rid == "Q1":
                if not feedback:
                    return [RECORD_SAMPLE]
                if feedback[0]["name"] == "record_evidence":
                    return [
                        (
                            "update_claim",
                            {
                                "claims": [
                                    {"statement": "State closed.", "sources": ["E1"]},
                                ]
                            },
                        )
                    ]
            if rid == "Q2" and not feedback:
                with store.transaction(write=False) as tx:
                    assert "E1" not in material_delivered(tx, CASE, ctx["instance_handle"])
                return [("inspect_evidence", {"ref": "E1"})]
            authors.append(ctx["instance_handle"])
            return [
                (
                    "report",
                    {
                        "request_id": rid,
                        "coverage": "FULL_MECHANISM",
                        "verdict": "SUPPORTED",
                        "references": ["C1"],
                        "reason": "Closure blocks this path.",
                    },
                ),
                WAIT,
            ]
        if ctx["events"]:
            [report] = [event["message"] for event in ctx["events"]]
            name, args = proposal(report["hypothesis"], [report["message_id"]])
            if report["request_id"] == "Q1":
                args["locations"].append({**args["locations"][0], "object": "input"})
            else:
                args["locations"][0]["object"] = "output"
                args["summary"] = "Output is closed."
            return [(name, args)]
        if not feedback:
            append_observation(store)
            return [hypotheses(2), RECORD_SAMPLE]
        if feedback[0]["name"] == "update_hypothesis":
            targets.extend(item["ref"] for item in feedback[0]["hypotheses"])
            return [request("H1", "Review input."), WAIT]
        if feedback[0]["result"] == "R1":
            progress = feedback[0]["diagnostic_progress"]
            [review] = progress["reviews"][targets[0]]
            assert review["verdict"] == "SUPPORTED" and review["applicable"]
            assert progress["open_hypotheses"] == targets[1:]
            return [request("H2", "Review output."), WAIT]
        assert feedback[0]["result"] == "R2", feedback
        assert [r["result_ref"] for r in feedback[0]["saved_results"]] == ["R1", "R2"]
        return [("finish_diagnosis", {"results": ["R1", "R2", "R1"]})]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert len(set(authors)) == 2
    assert result.status == "COMPLETED"
    assert result.diagnostic_decision == "complete"
    assert [(r.result_id, len(r.locations)) for r in result.diagnosis_result.results] == [
        ("R1", 2), ("R2", 1),
    ]
    assert [next(iter(row.mechanisms)) for row in result.diagnosis_result.results] == [
        stored_pin(store, pin) for pin in targets
    ]
    with store.transaction(write=False) as tx:
        assert result.diagnosis_result.source_bindings["E1"].citation_actors == (
            tx.execution(CASE)[0],
        )
        assert [msg["sender"] for msg in formal_reports(tx, CASE)] == authors
        assert "E1" in material_delivered(tx, CASE, authors[1])


async def test_first_assignment_rolls_back_and_recovers(tmp_path, monkeypatch):
    from anthill.infrastructure.storage.sqlite_store import DomainTransaction

    store = SQLiteDomainStore(tmp_path / "rollback.db")
    run, enqueue = runtime.run_case, DomainTransaction.enqueue

    def interrupt(tx, case, actor, sequence):
        enqueue(tx, case, actor, sequence)
        if tx.instances(case)[actor]["capability"] == HVA:
            raise RuntimeError("interrupted enqueue")

    async def restart(store, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(DomainTransaction, "enqueue", interrupt)
            with pytest.raises(RuntimeError, match="interrupted enqueue"):
                await run(store, case, **kwargs)
        with store.transaction(write=False) as tx:
            assert len(tx.instances(case)) == 1 and not tx.relations(case)
            assert tx.next_request_id(case) == "Q1"
            assert not any(e["kind"] == "agent_created" for e in tx.diagnosis_events(case))
        kwargs["recover"] = True
        return await run(SQLiteDomainStore(store.path), case, **kwargs)

    monkeypatch.setattr(runtime, "run_case", restart)

    def respond(ctx):
        if ctx["capability"] == HVA:
            assert ctx["inbound"] == ["Q1"]
            return [inconclusive("Q1", "No observation."), WAIT]
        feedback = ctx["projection"]["feedback"]
        if not feedback:
            return [hypotheses(1)]
        if feedback[0]["name"] == "update_hypothesis":
            return [request("H1", "Investigate."), WAIT]
        if ctx["events"]:
            return [("save_diagnosis", {"kind": "ABSTAIN", "reason": "No evidence."})]
        return [("finish_diagnosis", {"results": ["R1"]})]

    result, wires = await diagnose(store, monkeypatch, respond)
    assert result.status == "ABSTAINED" and len(wires) == 5
    with store.transaction(write=False) as tx:
        assert len(tx.instances(CASE)) == 2 and not tx.relations(CASE)
        assert len(list(formal_reports(tx, CASE))) == 1


async def test_queued_verification_survives_multiple_reassignments(tmp_path, monkeypatch):
    from anthill.contracts.errors import ContractViolation
    from anthill.infrastructure.storage.sqlite_store import DomainTransaction

    store = SQLiteDomainStore(tmp_path / "moved.db")
    run, enqueue, turn = runtime.run_case, DomainTransaction.enqueue, loop._turn

    def interrupt(tx, case, actor, sequence):
        enqueue(tx, case, actor, sequence)
        event = tx.diagnosis_event(case, sequence)
        if event["kind"] == "request_reassigned" and event["request_id"] == "Q2":
            raise RuntimeError("during queue transfer")

    async def pause(db, case, actor, *args, **kwargs):
        if actor == "A3":
            raise RuntimeError("before new delivery")
        return await turn(db, case, actor, *args, **kwargs)

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(DomainTransaction, "enqueue", interrupt)
            with pytest.raises(RuntimeError, match="during queue transfer"):
                await run(db, case, **kwargs)
        with db.transaction(write=False) as tx:
            assert len(tx.instances(case)) == 2 and tx.instances(case)["A2"]["status"] == "RUNNING"
            assert list(tx.relations(case).values()) == [("A1", "A2")] * 3
            assert not tx.request_transitions(case, "Q1")
        kwargs["recover"] = True
        with monkeypatch.context() as fault:
            fault.setattr(loop, "_turn", pause)
            with pytest.raises(RuntimeError, match="before new delivery"):
                await run(SQLiteDomainStore(db.path), case, **kwargs)
        with db.transaction() as tx:
            assert list(tx.relations(case).values()) == [("A1", "A3")] * 3
            with pytest.raises(ContractViolation, match="OPEN_REQUEST_REVISION_CONFLICT"):
                tx.reassign_request(case, "Q1", "A2", "A1")
        return await run(SQLiteDomainStore(db.path), case, **kwargs)

    monkeypatch.setattr(runtime, "run_case", restart)
    notices = []
    first = {}

    def respond(ctx):
        if ctx["capability"] == GDA:
            if not ctx["projection"]["feedback"] and not notices:
                return [hypotheses(1)]
            if ctx["projection"]["feedback"][0]["name"] == "update_hypothesis":
                return [request("H1", part) for part in ("First", "Second", "Third")] + [WAIT]
            if len(notices) == 3:
                return [WAIT]
            notices.extend(e["message"]["request_id"] for e in ctx["events"])
            return [WAIT]
        [rid] = ctx["inbound"]
        actor = ctx["instance_handle"]
        if ctx["events"]:
            [event] = ctx["events"]
            assert event["message"]["receiver"] == actor
            assert event["message"]["message_id"] == rid
        if first.setdefault(rid, actor) == actor:
            return [("read_observation", {"purpose": "Check missing output.", "observation": "O99"})]
        return [inconclusive(rid, "No capture."), WAIT]

    await diagnose(store, monkeypatch, respond)
    assert notices == ["Q1", "Q2", "Q3"]
    with store.transaction(write=False) as tx:
        moves = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "request_reassigned"]
        assert [(e["request_id"], e["active_recovery"]) for e in moves] == [
            ("Q1", True), ("Q2", False), ("Q3", False),
            ("Q2", True), ("Q3", False), ("Q3", True),
        ]
        assert not tx.relations(CASE)
        assert {tx.message(CASE, rid)["receiver"] for rid in notices} == {"A2"}
        assert [(m["request_id"], m["sender"]) for m in formal_reports(tx, CASE)] == [
            ("Q1", "A3"), ("Q2", "A4"), ("Q3", "A5"),
        ]


@pytest.mark.parametrize("concurrency", [1, 2])
async def test_stalled_verifier_reuses_investigation_and_finishes(tmp_path, monkeypatch, concurrency):
    from anthill.host.budget import BudgetResource
    from anthill.host.grounding import received_content

    store = SQLiteDomainStore(tmp_path / "takeover.db")
    read = ("read_observation", {"observation_id": "O1", "line_range": [1, 1]})
    turns = Counter()
    report = ("report", {"request_id": "Q1", "coverage": "FULL_MECHANISM", "verdict": "SUPPORTED",
                         "references": ["C1"], "reason": "Closure blocks the path."})

    def content(ctx, payload):
        if ctx["instance_handle"] == "A3":
            payload["choices"][0]["message"]["content"] = (
                "<assessment>The state was closed.</assessment><gap>Check impact.</gap>"
                "<plan>Repeat the original read forever.</plan>"
            )

    def respond(ctx):
        actor = ctx["instance_handle"]
        turns[actor] += 1
        n = turns[actor]
        view = ctx["projection"]
        if actor == "A1":
            return [("handoff", {"receiver": GDA, "references": []})]
        if actor == "A2":
            if n == 1:
                append_observation(store)
                return [hypotheses(1), RECORD_SAMPLE, read]
            if n == 2:
                return [request("H1@1", "Verify closure."), WAIT]
            if n == 3:
                [event] = ctx["events"]
                msg = event["message"]
                assert (msg["sender"], msg["request_id"], msg["hypothesis"]) == ("A4", "Q1", "H1@1")
                return [("save_diagnosis", {
                    "kind": "CONCLUDE", "hypothesis": "H1@1", "reports": [msg["message_id"]],
                    "summary": "The closed state explains the missing entry.",
                    "locations": [{"device": "EXAMPLE", "object": "closed state record",
                                   "fault_kind": "OPERATIONAL", "sources": ["E1"]}],
                })]
            assert n == 4 and view["feedback"][0].get("result_ref") == "R1", view["feedback"]
            return [("finish_diagnosis", {"results": ["R1"]})]
        assert ctx["inbound"] == ["Q1"]
        if actor == "A3":
            if n == 1:
                return [read]
            if n == 2:
                return [("update_claim", {"claims": [{"statement": "State closed.", "sources": ["E1"]}]})]
            return [read]
        assert actor == "A4"
        if n == 1:
            assert ctx["events"][0]["message"]["instruction"] == "Verify closure."
            assert not view["native_history"] and "stall_feedback" not in ctx
            assert "Repeat the original" not in str(ctx)
            assert "prior_investigation" not in view and "investigation_memory" not in view
            assert "The state was closed." not in str(ctx) and "Check impact." not in str(ctx)
            assert [row["observation_id"] for group in view["observation_summary"].values()
                    for row in group] == ["O1"]
            assert "C1@1" in view["material_refs"]
            assert view["evidence_index"][0]["consumption"] == "INDEX_ONLY"
            return [report]
        if n == 2:
            assert view["feedback"][0]["reason_code"] == "REPORT_INDEPENDENT_EVIDENCE_REQUIRED", view["feedback"]
            return [read]
        assert n == 3
        return [report, WAIT]

    submitted = []
    result, wires = await diagnose(
        store, monkeypatch, respond, root=SCOPING, wire_reply=content,
        max_concurrent_model_calls=concurrency, submitted=submitted,
    )
    takeover = [
        body["messages"] for ctx, body in zip(wires, submitted, strict=True)
        if ctx["instance_handle"] == "A4"
    ]
    assert len(takeover) == 3
    assert [m["role"] for m in takeover[0]] == ["system", "user"]
    for messages in takeover:
        assert "The state was closed." not in str(messages)
        assert "Check impact." not in str(messages)
        assert "Repeat the original" not in str(messages)
    assert result.status == "COMPLETED"
    with store.transaction(write=False) as tx:
        assert tx.message(CASE, "Q1")["receiver"] == "A3"
        assert tx.instances(CASE)["A3"]["status"] == "DONE"
        [review] = formal_reports(tx, CASE)
        assert review["sender"] == "A4" and review["request_id"] == "Q1"
        [saved] = result.diagnosis_result.results
        assert result.diagnostic_decision == "complete"
        assert saved.reports == {review["hypothesis"]: (review["message_id"],)}
        assert result.diagnosis_result.evidence_ids == ("E1",)
        assert received_content(tx, CASE, "A4")("E1")
        assert not tx.relations(CASE)
        assert tx.budget(CASE)[1].used[BudgetResource.LLM_CALL] == len(wires)
        [closed] = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "closed"]
        assert closed["outcome"] == "REPORTED" and closed["message_id"] == review["message_id"]
