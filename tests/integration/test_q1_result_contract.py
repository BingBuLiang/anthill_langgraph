"""Replay CTBench terminal actions against the recorded evidence and delivery journal."""
from copy import deepcopy
from json import dumps, loads
import os
from pathlib import Path
from shutil import copytree
import sqlite3
from time import time

import pytest

from anthill.agents.registry import AgentRoleRegistry
from anthill.case.records import CaseStatus, OutputSpec
from anthill.case.result_contract import ResponseAnchor
from anthill.case.results import admit_finish
from anthill.ctbench.output import scoring_line
from anthill.evidence.epochs import current_epochs
from anthill.evidence.references import ReferenceIssue
from anthill.host.dispatch import dispatch
from anthill.host.executor import runtime_hooks
from anthill.host.history import record_reply, repetition_feedback
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize(("change", "field"), [
    ({"fault_reason": "An explanatory sentence"}, "fault_reason"),
    ({"fault_port": None}, "fault_port"),
    ({"fault_port": "Vlanif 120"}, "fault_port"),
    ({"fault_port": "Vlanif121"}, "fault_port"),
    ({"fault_port": None, "destination": "192.0.2.0/24", "fault_reason": "blackhole route"}, "destination"),
    ({"destination": "192.0.2.6"}, "destination"),
])
def test_scoring_rejects_invalid_anchor_fields(change, field):
    output = OutputSpec(format="LINE_RECORDS", fields=("fault-node", "fault-port", "fault-reason"),
                        fault_reasons_by_locator={"fault-port": ("interface IP error",),
                                                  "destination-IP": ("blackhole route",)})
    values = dict(device="DEVICE", object="interface Vlanif120", entry="ip address 192.0.2.1 255.255.255.0",
                  evidence="span:example", fault_kind="INCORRECT",
                  fault_port="Vlanif120", fault_reason="interface IP error")
    with pytest.raises(ReferenceIssue) as rejected:
        scoring_line(ResponseAnchor(**(values | change)), output, "selected[0].anchors[0]")
    assert rejected.value.field == f"selected[0].anchors[0].{field}"
    assert scoring_line(ResponseAnchor(**values), output, "anchor") == "DEVICE;Vlanif120;interface IP error"


def test_recorded_q1_proposal_and_finish(tmp_path):
    trace = os.environ.get("ANTHILL_Q1_RESULT_TRACE")
    if not trace:
        pytest.skip("Set ANTHILL_Q1_RESULT_TRACE to replay the archived Q1 case.")
    archived = Path(trace).resolve() / "state.sqlite3"
    replay = tmp_path / "state.sqlite3"
    with sqlite3.connect(archived.as_uri() + "?immutable=1", uri=True) as source:
        with sqlite3.connect(replay) as branch:
            source.backup(branch)
            turns = branch.execute("SELECT turn,actor,reply FROM model_turns WHERE reply IS NOT NULL ORDER BY rowid")
            turns = turns.fetchall()
            proposal_call, = loads(turns[28][2])["tool_calls"]
            finish_call, = loads(turns[31][2])["tool_calls"]
            assert proposal_call["function"]["name"] == "propose_result"
            assert finish_call["function"]["name"] == "finish"
            proposal = loads(proposal_call["function"]["arguments"])
            finish = loads(finish_call["function"]["arguments"])
            case, actor, limits = branch.execute("SELECT case_id,owner,limits FROM cases").fetchone()
            assert actor == turns[28][1] == turns[31][1] == "diagnosis.general"
            history, bases = [], {}
            for turn, _, reply_json in turns[31:]:
                events = [loads(j) for j, in branch.execute(
                    """SELECT payload FROM diagnosis_events WHERE json_extract(payload,'$.turn')=?
                       ORDER BY sequence""", (turn,),
                )]
                bases[turn] = next(row["basis"] for row in events if row["kind"] == "invoked")
                history.append((loads(reply_json), [row for row in events if row["kind"] == "action"]))
            assert len(history) == 39
            assert all(loads(reply["tool_calls"][0]["function"]["arguments"]) == finish
                       and events[0]["reason_code"] == "CTBENCH_ANSWER_FIELDS"
                       for reply, events in history)

            def repeat_at(n):
                return repetition_feedback(history[:n], bases[turns[30+n][0]], bases.get,
                                           role=actor, is_owner=True, has_request=False)

            assert repeat_at(2) is None
            for n in (3, 39):
                reminder = repeat_at(n)
                assert reminder["tool"] == "finish" and "propose_result" in reminder["guidance"]
            cutoff, basis_json = branch.execute(
                """SELECT sequence,payload FROM diagnosis_events
                   WHERE json_extract(payload,'$.kind')='invoked' AND json_extract(payload,'$.turn')=?""",
                (turns[31][0],),
            ).fetchone()
            revision = loads(basis_json)["basis"]["case"]
            # Branch only the execution cursor and lifecycle at turn 32. All source,
            # claim, HVA, message, delivery and Result records are from the archive.
            branch.execute("DELETE FROM diagnosis_events WHERE sequence>=?", (cutoff,))
            branch.executemany("DELETE FROM model_turns WHERE turn=?", [(t[0],) for t in turns[31:]])
            branch.execute("UPDATE instances SET status='RUNNING',ready=1 WHERE capability=?", (actor,))
            branch.execute(
                """UPDATE cases SET revision=?,payload=json_set(payload,'$.status','RUNNING','$.revision',?),
                   limits=? WHERE case_id=?""",
                (revision, revision, dumps(loads(limits) | {"deadline": time() + 60}), case),
            )
    copytree(archived.with_name("state.sqlite3.raw_outputs"), replay.with_name("state.sqlite3.raw_outputs"))
    store = SQLiteDomainStore(replay)
    roles = AgentRoleRegistry.from_package()
    with store.transaction(write=False) as tx:
        epochs = current_epochs(tx, case)
        initial_results = sum(e["kind"] == "result_proposed" for e in tx.diagnosis_events(case))
    hooks = runtime_hooks(roles=roles, read_gateway=None, capabilities=None, epochs=epochs,
                          allow_model_raw_output=True, store=store, workbench_enabled=False)

    def act(turn, name, arguments):
        with store.transaction() as tx:
            tx.claim_turn(case, actor, turn)
            record_reply(tx, case, actor, turn, {"tool_calls": [
                {"id": turn, "type": "function", "function": {"name": name, "arguments": dumps(arguments)}},
            ]})
            event = dispatch(
                tx, case, turn, 0, roles=roles,
                tools={tag: hooks["tools"][tag] for tag in roles.get(actor).tool_tags},
                authorize=hooks["authorize"], resolve=hooks["resolve"], admit_finish=admit_finish,
            )
            tx.end_turn(case, turn)
            return event

    bad = act("replay-q1-turn29", "propose_result", proposal)
    assert bad["outcome"] == "REJECTED" and "result" not in bad
    assert bad["reason_code"] == "CTBENCH_ANSWER_FIELDS"
    assert bad["detail"][0]["field_path"] == "selected[0].anchors[0].fault_reason"
    assert "category" in bad["detail"][0]["message"]
    with store.transaction(write=False) as tx:
        assert sum(e["kind"] == "result_proposed" for e in tx.diagnosis_events(case)) == initial_results

    legacy = act("replay-q1-turn32", "finish", finish)
    assert legacy["reason_code"] == "CTBENCH_ANSWER_FIELDS", legacy
    [detail] = legacy["detail"]
    assert detail["field_path"] == "selected[0].anchors[0].fault_reason"
    assert "category" in detail["message"]
    assert "propose_result" in detail["next_step"] and "finish.content" in detail["next_step"]

    corrected = deepcopy(proposal)
    anchor = corrected["selected"][0]["anchors"][0]
    anchor.update(fault_reason="interface IP error")
    missing_port = act("replay-q1-without-port", "propose_result", corrected)
    assert missing_port["detail"][0]["field_path"] == "selected[0].anchors[0].fault_port"
    anchor["fault_port"] = "Vlanif120"
    admitted = act("replay-q1-corrected-proposal", "propose_result", corrected)
    assert admitted["outcome"] == "EXECUTED", admitted
    missing_evaluation = act("replay-q1-without-evaluation", "finish", {
        **finish, "references": [admitted["result"]],
    })
    assert missing_evaluation["reason_code"] == "RCA_EVALUATION_NOT_CITED_OR_DELIVERED", missing_evaluation
    with store.transaction(write=False) as tx:
        assert tx.get(case).status is CaseStatus.RUNNING
    final = act("replay-q1-corrected-finish", "finish", {
        **finish, "references": [admitted["result"], *finish["references"][1:]],
    })
    assert final["outcome"] == "ACCEPTED", final
    with store.transaction(write=False) as tx:
        result = tx.get(case)
        assert result.status is CaseStatus.COMPLETED
        assert result.diagnosis_result.proposal.evaluation_refs == tuple(finish["references"][1:])
        [bound] = result.diagnosis_result.proposal.anchors
        assert (bound.fault_port, bound.fault_reason) == ("Vlanif120", "interface IP error")
