"""Replay the archived two-target GDA request without contacting the lab or a provider."""

from json import dumps, loads
import os
from pathlib import Path
from shutil import copytree
import sqlite3
from time import time

import pytest
from test_interaction_history_completion import copy_history_fixture

from anthill.agents.registry import AgentRoleRegistry
from anthill.evidence.epochs import current_epochs
from anthill.host.dispatch import dispatch
from anthill.host.executor import runtime_hooks
from anthill.host.history import confirm_delivery, record_reply
from anthill.host.report_authority import formal_request
from anthill.host.history import delivered_messages
from anthill.host.session import load_context
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def test_q1_report_requires_both_requested_reviews(tmp_path):
    trace = os.environ.get("ANTHILL_Q1_REPORT_TRACE")
    if not trace:
        pytest.skip("Set ANTHILL_Q1_REPORT_TRACE to replay the archived two-target Q1 case.")
    archive = Path(trace).resolve() / "state.sqlite3"
    replay = tmp_path / "state.sqlite3"
    with sqlite3.connect(archive.as_uri() + "?mode=ro&immutable=1", uri=True) as source:
        with sqlite3.connect(replay) as db:
            copy_history_fixture(source, db)
            case, caller, limits = db.execute("SELECT case_id,owner,limits FROM cases").fetchone()
            rows = db.execute("""
                SELECT e.payload,t.reply FROM diagnosis_events e JOIN model_turns t
                  ON t.case_id=e.case_id AND t.turn=json_extract(e.payload,'$.turn')
                WHERE json_extract(e.payload,'$.kind')='action'
                  AND json_extract(e.payload,'$.name') IN ('request','evaluate_independently','report')
                ORDER BY e.sequence
            """)
            calls = []
            for payload, reply in rows:
                event = loads(payload)
                call = loads(reply)["tool_calls"][event["ordinal"]]
                calls.append((event, loads(call["function"]["arguments"])))
            [(sent, request)] = [(e, a) for e, a in calls if e["name"] == "request"]
            [(completed, evaluation)] = [(e, a) for e, a in calls if
                                         e["name"] == "evaluate_independently" and e["outcome"] == "EXECUTED"]
            reports = [(e, a) for e, a in calls if e["name"] == "report"]
            assert len(reports) == 16
            assert all(e["reason_code"] == "REPORT_EVALUATION_REQUIRED" for e, _ in reports)
            actor, request_id = request["receiver"], sent["request_id"]
            assert caller == sent["actor"] == "diagnosis.general"
            assert actor == completed["actor"] == "diagnosis.verifier"
            assert evaluation["request_id"] == request_id
            [hypothesis, claim] = [r for r in request["references"] if r.startswith(("hyp:", "claim:"))]
            request["targets"] = [hypothesis, claim]
            request["references"] = [r for r in request["references"] if r not in request["targets"]]
            db.execute("UPDATE messages SET pins=? WHERE message_id=?",
                       (dumps({k: request[k] for k in ("targets", "references")}), request_id))
            assert evaluation["evaluation"]["target_ref"] == hypothesis and claim.startswith("claim:")

            # Rewind only the disposable branch to the recorded, delivered model response
            # immediately before its first successful evaluation was committed.
            turn = completed["turn"]
            revision, = db.execute("""
                SELECT json_extract(payload,'$.basis.case') FROM diagnosis_events
                WHERE json_extract(payload,'$.kind')='invoked' AND json_extract(payload,'$.turn')=?
            """, (turn,)).fetchone()
            db.execute("""DELETE FROM diagnosis_events WHERE sequence>=(
                SELECT sequence FROM diagnosis_events WHERE json_extract(payload,'$.kind')='independent_evaluation'
            )""")
            db.execute("DELETE FROM model_turns WHERE rowid>(SELECT rowid FROM model_turns WHERE turn=?)", (turn,))
            db.execute("UPDATE model_turns SET finished=0 WHERE turn=?", (turn,))
            db.execute("UPDATE instances SET status='SUSPENDED'")
            db.execute("UPDATE instances SET status='RUNNING',ready=1 WHERE capability=?", (actor,))
            db.execute("INSERT INTO open_requests VALUES(?,?,?,?)", (case, request_id, caller, actor))
            db.execute("""
                UPDATE cases SET revision=?,payload=json_set(payload,'$.status','RUNNING','$.revision',?),
                  limits=? WHERE case_id=?
            """, (revision, revision, dumps(loads(limits) | {"deadline": time() + 120}), case))
    copytree(archive.with_suffix(".sqlite3.raw_outputs"), replay.with_suffix(".sqlite3.raw_outputs"))
    store = SQLiteDomainStore(replay)
    roles = AgentRoleRegistry.from_package()
    with store.transaction(write=False) as tx:
        epochs = current_epochs(tx, case)
        message, targets = formal_request(tx, case, request_id)
        assert targets == (hypothesis, claim)
        assert {key: message[key] for key in request} == request
    hooks = runtime_hooks(roles=roles, read_gateway=None, capabilities=None, epochs=epochs,
                          allow_model_raw_output=True, store=store, workbench_enabled=False)
    options = dict(roles=roles, validate_report=hooks["validate_report"],
                   tools={tag: hooks["tools"][tag] for tag in roles.get(actor).tool_tags},
                   authorize=hooks["authorize"], resolve=hooks["resolve"])
    with store.transaction() as tx:
        assert dispatch(tx, case, sent["turn"], sent["ordinal"], **options) == sent
        basis = tx.turn_basis(case, turn)
        original_ref = completed["result"]["evaluation_ref"]
        judgment = dict(evaluation["evaluation"])
        judgment["reason"] = judgment.pop("content")
        tx.end_turn(case, turn)

    def act(identity, name, arguments):
        with store.transaction() as tx:
            tx.claim_turn(case, actor, identity)
            tx.record(case, kind="invoked", actor=actor, turn=identity, selected=[], basis=basis)
            record_reply(tx, case, actor, identity, {"role": "assistant", "tool_calls": [{
                "id": identity, "type": "function", "function": {"name": name, "arguments": dumps(arguments)},
            }]})
            event = dispatch(tx, case, identity, 0, **options)
            tx.end_turn(case, identity)
            return event

    for index, (_, recorded) in enumerate(reports):
        assert recorded["request_id"] == request_id and original_ref in recorded["references"]
        rejected = act(f"report-{index}", "report", {"request_id": request_id, "reviews": [judgment]})
        assert rejected["outcome"] == "REJECTED" and rejected["reason_code"] == "REPORT_REVIEWS_REQUIRED"
        [detail] = rejected["detail"]
        assert detail["required_targets"] == [hypothesis, claim]
        assert detail["reviewed_targets"] == [hypothesis]
        assert detail["missing_targets"] == [claim]
        assert "reviews" in detail["next_step"] and "REPORT" in detail["next_step"]

    with store.transaction(write=False) as tx:
        assert tx.relations(case) == {request_id: (caller, actor)} and not tx.pending(case, caller)
        assert not any(e.get("outcome") == "REPORTED" for e in tx.diagnosis_events(case))
        last = hooks["project"](tx, case, actor, tx.history(case, actor)[-1:])["native_history"][-1]
        assert last["role"] == "tool" and loads(last["content"])["detail"] == [detail]

    both = [judgment, {
        "target_ref": claim, "coverage": "PARTIAL", "verdict": "UNDETERMINED", "references": [],
        "reason": "The location of the configuration error remains unresolved.",
    }]
    accepted = act("complete-report", "report", {"request_id":request_id, "reviews":both})
    assert accepted["outcome"] == "ACCEPTED"
    with SQLiteDomainStore(replay).transaction() as tx:
        assert not tx.relations(case) and tx.instances(case)[caller]["status"] == "RUNNING"
        assert accepted["message_id"] not in dict(delivered_messages(tx, case, caller))
        ctx = load_context(tx, case, caller, roles, hooks["authorize"], hooks["resolve"], project=None)
        [incoming] = ctx["events"]
        message = incoming["message"]
        assert message["primitive"] == "REPORT" and message["request_id"] == request_id
        assert [r["target_ref"] for r in message["reviews"]] == [hypothesis, claim]
        assert [r["reason"] for r in message["reviews"]] == [r["reason"] for r in both]
        tx.claim_turn(case, caller, "receive-report")
        assert confirm_delivery(tx, case, caller, "receive-report", ctx, [incoming["sequence"]], [])
        tx.end_turn(case, "receive-report")
    with SQLiteDomainStore(replay, read_only=True).transaction(write=False) as tx:
        assert dict(delivered_messages(tx, case, caller))[accepted["message_id"]] == [hypothesis, claim]
        [closure] = [e for e in tx.diagnosis_events(case) if e["kind"] == "closed"]
        assert closure["request_id"] == request_id and closure["outcome"] == "REPORTED"
