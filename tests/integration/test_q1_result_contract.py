"""Replay CTBench terminal actions against the recorded evidence and delivery journal.

Frozen observations stay immutable. Where named below, the fixture re-expresses
retired Result fields in the temporary branch; this is not an exact old-wire replay.
"""
import os
import sqlite3
from copy import deepcopy
from functools import partial
from json import dumps, loads
from pathlib import Path
from shutil import copytree
from time import time

import httpx
import pytest
from test_interaction_history_completion import copy_history_fixture

from anthill.agents.registry import AgentRoleRegistry
from anthill.case.records import CaseStatus, OutputSpec
from anthill.case.result import FaultLocation, TaskOutputSelection
from anthill.context.feedback import repetition_feedback
from anthill.context.projection import load_context
from anthill.contracts.references import ReferenceIssue
from anthill.ctbench.output import scoring_line, validate_outputs
from anthill.host.dispatch import dispatch
from anthill.case.records import current_epochs
from anthill.host.executor import runtime_hooks, validate_runtime_input
from anthill.host.history import confirm_delivery, record_reply
from anthill.host.tools import ACTIONS, action_tools
from anthill.host.tools import native_actions
from anthill.host.results import TERMINAL_PROPOSAL, _result_binder, admit_finish
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.infrastructure.diagnosis_graph_export import load_snapshot
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.entrypoints.application import recover_diagnosis_trace
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.result_proposals import SaveDiagnosis


def _reexpress_archived_locations(proposal):
    """Translate only test proposal shape. Keep actual archived sources and scoring choices."""
    for choice in proposal["selected"]:
        anchors = choice.pop("anchors")
        choice["locations"] = [
            {
                "device": item["device"], "object": item["object"],
                "fault_kind": item.get("fault_kind") or "OPERATIONAL",
                "references": [item["evidence"]],
            }
            for item in anchors
        ]
        choice["output_selections"] = [
            {"location_index": index, **{
                key: item[key] for key in ("destination", "fault_port", "fault_reason")
                if item.get(key) is not None
            }}
            for index, item in enumerate(anchors)
            if any(item.get(key) is not None for key in ("destination", "fault_port", "fault_reason"))
        ]


def _flatten_archived_result(proposal):
    [choice] = proposal.pop("selected")
    for symptom in proposal["explained_symptoms"]:
        assert symptom.pop("hypotheses") == [choice["hypothesis"]]
    proposal.update(choice)


def _archived_save_args(action):
    """Map just a replayed CONCLUDE to the current wire without repairing its contents."""
    args = deepcopy(action)
    kind = args.pop("kind")
    assert kind == "CONCLUDE"
    args["sources"] = args.pop("basis")
    args["explains"] = args.pop("explained_symptoms")
    for symptom in args["explains"]:
        symptom["reason"] = symptom.pop("explanation")
    for location in args.get("locations", ()):
        location["sources"] = location.pop("references")
    for output in args.pop("output_selections", ()):
        index = output.pop("location_index")
        assert 0 <= index < len(args["locations"])
        args["locations"][index].setdefault("outputs", []).append(output)
    if "locations" in args:
        assert SaveDiagnosis.model_validate(args).terminal() == TERMINAL_PROPOSAL.validate_python(action)
    return args


def _branch_reports(db, *, reexpress_q1=False):
    """Use only the archived judgments actually carried by confirmed REPORTs in this test copy."""
    rows = [(seq, loads(payload)) for seq, payload in db.execute(
        "SELECT sequence,payload FROM diagnosis_events ORDER BY sequence"
    )]
    judgments = {e["ref"]: e for _, e in rows if e["kind"] == "independent_evaluation"}
    by_sequence = {seq: e["message_id"] for seq, e in rows if e.get("outcome") == "REPORTED"}
    adopted = {}
    for seq, event in rows:
        if event["kind"] == "delivery":
            for key, pins in event["references"].items():
                mid = by_sequence.get(int(key))
                selected = [judgments[pin] for pin in pins if pin in judgments]
                if not mid or not selected:
                    continue
                rid, sender, receiver, stored = db.execute(
                    "SELECT request_id,sender,receiver,pins FROM messages WHERE message_id=?", (mid,)
                ).fetchone()
                assert int(key) in event["confirmed"] and receiver == event["actor"]
                assert all(e["ref"] in loads(stored) and e["actor"] == sender and e["request_id"] == rid
                           for e in selected)
                [original] = db.execute("SELECT pins FROM messages WHERE message_id=?", (rid,)).fetchone()
                pins_in = loads(original)
                # Only a single archived hypothesis with actual Claim sources is representable.
                [target] = [pin for pin in pins_in if pin.startswith("hyp:")]
                [judgment] = selected
                item = dict(judgment["evaluation"])
                assert item.pop("target_ref") == target
                assert all(pin.startswith("claim:") for pin in item["references"])
                item["hypothesis"] = target
                item["reason"] = item.pop("content")
                adopted[judgment["ref"]] = mid
                db.execute("UPDATE messages SET content=?, pins='{}' WHERE message_id=?", (
                    dumps({"hypothesis": target, "targets": []}), rid,
                ))
                db.execute("UPDATE messages SET content=?, pins=? WHERE message_id=?",
                           (dumps(item), dumps(judgment["claim_basis"]), mid))
                event["references"][key] = [target, *item["references"]]
        elif event["kind"] == "result_proposed":
            if reexpress_q1:
                _reexpress_archived_locations(event["proposal"])
            for choice in event["proposal"]["selected"]:
                choice["reports"] = [adopted[ref] for ref in choice.pop("evaluations")]
            _flatten_archived_result(event["proposal"])
        else:
            continue
        db.execute("UPDATE diagnosis_events SET payload=? WHERE sequence=?", (dumps(event), seq))
    return adopted


async def _play_sdk_turn(store, case, actor, roles, hooks, monkeypatch, turn, reply):
    """Feed the recorded action through the real model boundary on the rewound SQLite branch."""
    def upstream(request):
        wire = loads(request.content)
        [finish] = [t["function"] for t in wire["tools"] if t["function"]["name"] == "finish_diagnosis"]
        refs = finish["parameters"]["properties"]["results"]
        assert refs["minItems"] == 1 and refs["items"]["pattern"] == "^R[1-9][0-9]*$"
        context = loads(wire["messages"][-1]["content"])
        assert all(notice["result_ref"] in context["projection"]["material_refs"]
                   for notice in context["projection"].get("diagnostic_coverage", ()))
        return httpx.Response(200, json={
            "id": "archived", "object": "chat.completion", "model": "offline", "created": 1,
            "choices": [{"index": 0, "finish_reason": "tool_calls",
                         "message": {"role": "assistant", **reply}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
        })

    class OfflineClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(**(kwargs | {"transport": httpx.MockTransport(upstream)}))

    tools = {tag: hooks["tools"][tag] for tag in roles.get(actor).tool_tags if tag not in ACTIONS}
    model = OpenAIStructuredModel(
        DiagnosisTrace(case, None), api_key="fixture-secret-not-in-archive-790c", roles=roles,
        base_url="https://mock.invalid/v1", model="offline",
        validate_input=lambda wire: validate_runtime_input(
            store, case, wire, hooks["resolve"], hooks["authorize"], project=hooks["project"],
        ),
    )
    with store.transaction() as tx:
        context = load_context(tx, case, actor, roles, hooks["authorize"], hooks["resolve"], hooks["project"])
        tx.claim_turn(case, actor, turn)
    with monkeypatch.context() as patch:
        patch.setattr(httpx, "AsyncClient", OfflineClient)
        message, reason, _, confirmed, materials = await model.invoke(
            roles.get(actor), context, action_tools() + [tool[0] for tool in tools.values()], 8192,
        )
    with store.transaction() as tx:
        assert confirm_delivery(tx, case, actor, turn, context, confirmed, materials)
        record_reply(tx, case, actor, turn, {**message, "tool_calls": native_actions(message, reason)})
        event = dispatch(tx, case, turn, 0, roles=roles, tools=tools,
                         authorize=hooks["authorize"], resolve=hooks["resolve"], admit_finish=partial(admit_finish, check_output=validate_outputs))
        tx.end_turn(case, turn)
        return event


@pytest.mark.parametrize(("change", "field"), [
    ({"fault_reason": "An explanatory sentence"}, "fault_reason"),
    ({"fault_port": None}, "fault_port"),
    ({"fault_port": "Vlanif 120"}, "fault_port"),
    ({"fault_port": None, "destination": "192.0.2.0/24", "fault_reason": "blackhole route"}, "destination"),
    ({"destination": "192.0.2.6"}, "destination"),
])
def test_scoring_rejects_invalid_explicit_output_fields(change, field):
    output = OutputSpec(format="LINE_RECORDS", fields=("fault-node", "fault-port", "fault-reason"),
                        adapter_options={"fault-port": ("interface IP error",),
                                                  "destination-IP": ("blackhole route",)})
    location = FaultLocation(device="DEVICE", object="interface Vlanif120", fault_kind="INCORRECT",
                             references=("E1",))
    values = dict(location_index=0, fault_port="Vlanif120", fault_reason="interface IP error")
    path = "output_selections[0]"
    with pytest.raises(ReferenceIssue) as rejected:
        scoring_line(location, TaskOutputSelection(**(values | change)), output, path)
    assert rejected.value.field == f"{path}.{field}"
    # The adapter validates the explicit field, not the location's natural-language object.
    assert scoring_line(location, TaskOutputSelection(**(values | {"fault_port": "Vlanif121"})),
                        output, path) == "DEVICE;Vlanif121;interface IP error"


async def test_recorded_q1_proposal_and_finish(tmp_path, monkeypatch):
    trace = os.environ.get("ANTHILL_Q1_RESULT_TRACE")
    if not trace:
        pytest.skip("Set ANTHILL_Q1_RESULT_TRACE to replay the archived Q1 case.")
    archived = Path(trace).resolve() / "state.sqlite3"
    replay = tmp_path / "state.sqlite3"
    with sqlite3.connect(archived.as_uri() + "?mode=ro&immutable=1", uri=True) as source:
        with sqlite3.connect(replay) as branch:
            copy_history_fixture(source, branch)
            turns = branch.execute("SELECT turn,actor,reply FROM model_turns WHERE reply IS NOT NULL ORDER BY rowid")
            turns = turns.fetchall()
            proposal_call, = loads(turns[28][2])["tool_calls"]
            finish_call, = loads(turns[31][2])["tool_calls"]
            assert proposal_call["function"]["name"] == "propose_result"
            assert finish_call["function"]["name"] == "finish"
            proposal = loads(proposal_call["function"]["arguments"])
            # The original wire omitted the field; only the saved Result added it.
            [wire_choice] = proposal["selected"]
            [wire_anchor] = wire_choice["anchors"]
            assert "expected_spec" not in wire_anchor
            _reexpress_archived_locations(proposal)
            finish = loads(finish_call["function"]["arguments"])
            case, actor, limits = branch.execute("SELECT case_id,owner,limits FROM cases").fetchone()
            assert actor == turns[28][1] == turns[31][1] == "diagnosis.general"
            history = []
            for turn, _, reply_json in turns[31:]:
                events = [loads(j) for j, in branch.execute(
                    """SELECT payload FROM diagnosis_events WHERE json_extract(payload,'$.turn')=?
                       ORDER BY sequence""", (turn,),
                )]
                history.append((loads(reply_json), [row for row in events if row["kind"] == "action"]))
            assert len(history) == 39
            assert all(loads(reply["tool_calls"][0]["function"]["arguments"]) == finish
                       and events[0]["reason_code"] == "CTBENCH_ANSWER_FIELDS"
                       for reply, events in history)

            def repeat_at(n):
                return repetition_feedback(history[:n])

            assert repeat_at(1) is None
            for n in (2, 3, 39):
                reminder = repeat_at(n)
                assert reminder["tool"] == "finish_diagnosis" and "save_diagnosis" in reminder["guidance"]
            cutoff, basis_json = branch.execute(
                """SELECT sequence,payload FROM diagnosis_events
                   WHERE json_extract(payload,'$.kind')='invoked' AND json_extract(payload,'$.turn')=?""",
                (turns[31][0],),
            ).fetchone()
            revision = loads(basis_json)["basis"]["case"]
            # Branch only the execution cursor and lifecycle at turn 32. All source,
            # claim, HVA, message, delivery and Result records are from the archive.
            branch.execute("DELETE FROM diagnosis_events WHERE sequence>=?", (cutoff,))
            mapping = _branch_reports(branch, reexpress_q1=True)
            for choice in proposal["selected"]:
                choice["reports"] = [mapping[ref] for ref in choice.pop("evaluations")]
            _flatten_archived_result(proposal)
            proposal = _archived_save_args(proposal)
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
    hooks = runtime_hooks(check_output=validate_outputs, roles=roles, read_gateway=None,  epochs=epochs,
                          allow_model_raw_output=True, store=store)

    async def act(turn, name, arguments):
        reply = {"tool_calls": [
            {"id": turn, "type": "function", "function": {"name": name, "arguments": dumps(arguments)}},
        ]}
        return await _play_sdk_turn(store, case, actor, roles, hooks, monkeypatch, turn, reply)

    bad = await act("replay-q1-turn29", "save_diagnosis", proposal)
    assert bad["outcome"] == "REJECTED" and bad["result"]["status"] == "REJECTED"
    assert "result" not in bad["result"]
    assert bad["reason_code"] == "CTBENCH_ANSWER_FIELDS"
    assert bad["detail"][0]["field_path"] == "locations[0].outputs[0].fault_reason"
    assert "category" in bad["detail"][0]["message"]
    with store.transaction(write=False) as tx:
        assert sum(e["kind"] == "result_proposed" for e in tx.diagnosis_events(case)) == initial_results

    legacy = await act(
        "replay-q1-turn32", "finish_diagnosis", {"note": finish["content"], "results": finish["references"][:1]},
    )
    assert legacy["reason_code"] == "CTBENCH_ANSWER_FIELDS", legacy
    [detail] = legacy["detail"]
    assert detail["field_path"] == "locations[0].outputs[0].fault_reason"
    assert "category" in detail["message"]
    assert "save_diagnosis" in detail["next_step"] and "finish_diagnosis.note" in detail["next_step"]

    corrected = deepcopy(proposal)
    selection = corrected["locations"][0]["outputs"][0]
    selection.update(fault_reason="interface IP error")
    missing_port = await act("replay-q1-without-port", "save_diagnosis", corrected)
    assert missing_port["outcome"] == "REJECTED"
    assert missing_port["detail"][0]["field_path"] == "locations[0].outputs[0].fault_port"
    selection["fault_port"] = "Vlanif120"
    admitted = await act("replay-q1-corrected-proposal", "save_diagnosis", corrected)
    assert admitted["outcome"] == "EXECUTED" and admitted["status"] == "SAVED", admitted
    final = await act("replay-q1-corrected-finish", "finish_diagnosis", {
        "note": finish["content"], "results": [admitted["result"]],
    })
    assert final["outcome"] == "ACCEPTED", final
    with store.transaction(write=False) as tx:
        result = tx.get(case)
        assert result.status is CaseStatus.COMPLETED
        adopted = corrected["reports"]
        assert tuple(ref for row in result.diagnosis_result.results for refs in row.reports.values() for ref in refs) == tuple(adopted)
        committed = result.diagnosis_result
        [location] = committed.results[0].locations
        [bound] = committed.results[0].output_selections
        assert location.references and bound.location_index == 0
        assert (bound.fault_port, bound.fault_reason) == ("Vlanif120", "interface IP error")
        expected = committed.model_dump(mode="json")
    trace = recover_diagnosis_trace(store, case)
    assert trace["diagnosis_result"] == expected
    assert trace["rendered_answer"] == f"{location.device};Vlanif120;interface IP error"
    assert load_snapshot(replay, case)["diagnosis_result"] == expected
    assert "anchors" not in expected["proposal"] and "anchor_bindings" not in expected


async def test_q1_finish_resolves_only_bound_evaluations(tmp_path, monkeypatch):
    root = os.environ.get("ANTHILL_TRACE_ROOT")
    if not root:
        pytest.skip("Set ANTHILL_TRACE_ROOT to replay the archived Q1 citation mismatch.")
    archive = Path(root).resolve() / "20261214-031158-Q1" / "state.sqlite3"
    replay = tmp_path / "state.sqlite3"
    with sqlite3.connect(archive.as_uri() + "?mode=ro&immutable=1", uri=True) as source:
        with sqlite3.connect(replay) as db:
            copy_history_fixture(source, db)
            case, actor, limits, payload = db.execute("SELECT case_id,owner,limits,payload FROM cases").fetchone()
            original = loads(payload)["diagnosis_result"]
            first, retry = db.execute("""
                SELECT turn,reply FROM model_turns WHERE reply IS NOT NULL ORDER BY rowid LIMIT 2 OFFSET 29
            """).fetchall()
            bad, corrected = [loads(loads(reply)["tool_calls"][0]["function"]["arguments"])["references"]
                              for _, reply in (first, retry)]
            result_ref, evaluation = corrected
            assert bad[:2] == corrected and len(bad) == 4
            assert original["proposal"]["evaluation_refs"] == [evaluation]
            # Keep every source, evaluation, REPORT receipt and proposal. Rewind only
            # the branch's execution cursor and lifecycle for the last two responses.
            cutoff, revision = db.execute("""
                SELECT sequence,json_extract(payload,'$.basis.case') FROM diagnosis_events
                WHERE json_extract(payload,'$.kind')='invoked' AND json_extract(payload,'$.turn')=?
            """, (first[0],)).fetchone()
            db.execute("DELETE FROM diagnosis_events WHERE sequence>=?", (cutoff,))
            report = _branch_reports(db, reexpress_q1=True)[evaluation]
            db.execute("DELETE FROM model_turns WHERE turn IN (?,?)", (first[0], retry[0]))
            db.execute("UPDATE instances SET status='SUSPENDED'")
            db.execute("UPDATE instances SET status='RUNNING',ready=1 WHERE capability=?", (actor,))
            db.execute("""
                UPDATE cases SET revision=?,payload=json_set(payload,'$.status','RUNNING','$.revision',?,
                    '$.diagnosis_result',null),limits=? WHERE case_id=?
            """, (revision, revision, dumps(loads(limits) | {"deadline": time() + 60}), case))
    copytree(archive.with_name("state.sqlite3.raw_outputs"), replay.with_name("state.sqlite3.raw_outputs"))
    store = SQLiteDomainStore(replay)
    roles = AgentRoleRegistry.from_package()
    with store.transaction(write=False) as tx:
        epochs = current_epochs(tx, case)
        [proposal] = [e for e in tx.diagnosis_events(case) if e["kind"] == "result_proposed"]
        assert proposal["ref"] == result_ref
        assert proposal["proposal"]["reports"] == [report]
        # Reconstitute the new source pin from real admission in the rewound branch.
        action = TERMINAL_PROPOSAL.validate_python(proposal["proposal"])
        _, fingerprint, _, _ = _result_binder(tx, tx.get(case), actor, None, validate_outputs)(action)
        proposal["fingerprint"] = fingerprint
        assert proposal["fingerprint"]
    # Only this scratch SQLite copy receives the re-expressed historical event.
    with sqlite3.connect(replay) as db:
        result = db.execute(
            "UPDATE diagnosis_events SET payload=? WHERE json_extract(payload,'$.ref')=? "
            "AND json_extract(payload,'$.kind')='result_proposed'",
            (dumps(proposal), result_ref),
        )
        assert result.rowcount == 1
    hooks = runtime_hooks(check_output=validate_outputs, roles=roles, read_gateway=None,  epochs=epochs,
                          allow_model_raw_output=True, store=store)

    invalid = loads(first[1])
    function = invalid["tool_calls"][0]["function"]
    function["name"] = "finish_diagnosis"
    function["arguments"] = dumps({"note": loads(function["arguments"])["content"], "results": bad})
    rejected = await _play_sdk_turn(store, case, actor, roles, hooks, monkeypatch, first[0], invalid)
    assert rejected["reason_code"] == "FINISH_PROPOSAL_REQUIRED"
    [issue] = rejected["detail"]
    assert issue["field_path"] == "results[1]" and issue["repair"] == "FINISH"
    with store.transaction(write=False) as tx:
        assert tx.get(case).status is CaseStatus.RUNNING and tx.get(case).diagnosis_result is None
        assert not any(e["kind"] == "finished" for e in tx.diagnosis_events(case))
    reply = loads(retry[1])
    function = reply["tool_calls"][0]["function"]
    content = loads(function["arguments"])["content"]
    function["name"] = "finish_diagnosis"
    function["arguments"] = dumps({"note": content, "results": [result_ref]})
    accepted = await _play_sdk_turn(store, case, actor, roles, hooks, monkeypatch, retry[0], reply)
    assert accepted["outcome"] == "ACCEPTED", accepted
    with SQLiteDomainStore(replay, read_only=True).transaction(write=False) as tx:
        record = tx.get(case)
        assert record.status is CaseStatus.COMPLETED
        [event] = [e for e in tx.diagnosis_events(case) if e["kind"] == "finished"]
        assert event["action_digest"] == tx.finish_digest(record.diagnosis_result, (event["turn"], event["tool_call_id"]))
        assert tuple(ref for row in record.diagnosis_result.results for refs in row.reports.values() for ref in refs) == (report,)
        events = tx.diagnosis_events(case)
        assert [e for e in events if e["kind"] == "result_proposed"] == [proposal]
        assert sum(e["kind"] == "finished" for e in events) == 1


async def test_q37_undelivered_basis_rejected_before_result_save(tmp_path, monkeypatch):
    root = os.environ.get("ANTHILL_TRACE_ROOT")
    if not root:
        pytest.skip("Set ANTHILL_TRACE_ROOT to replay the archived Q37 Result.")
    directory = Path(root).resolve() / "20261214-095450-Q37"
    archive = directory / "state.sqlite3"
    replay = tmp_path / "state.sqlite3"
    message = loads((directory / "sdk/0069-response.json").read_text())["body"]["choices"][0]["message"]
    [call] = message["tool_calls"]
    assert call["function"]["name"] == "propose_result"
    with sqlite3.connect(archive.as_uri() + "?mode=ro&immutable=1", uri=True) as source:
        with sqlite3.connect(replay) as db:
            copy_history_fixture(source, db)
            case, actor, limits = db.execute("SELECT case_id,owner,limits FROM cases").fetchone()
            assert actor == "diagnosis.general"
            assert db.execute("""
                SELECT count(*) FROM diagnosis_events WHERE json_extract(payload,'$.name')='finish'
                AND json_extract(payload,'$.reason_code')='DIAGNOSIS_BASIS_NOT_DELIVERED'
            """).fetchone() == (11,)
            cutoff, revision = db.execute("""
                SELECT sequence,json_extract(payload,'$.basis.case') FROM diagnosis_events
                WHERE json_extract(payload,'$.kind')='invoked' ORDER BY sequence LIMIT 1 OFFSET 68
            """).fetchone()
            db.execute("DELETE FROM diagnosis_events WHERE sequence>=?", (cutoff,))
            mapping = _branch_reports(db)
            args = loads(call["function"]["arguments"])
            [choice] = args["selected"]
            [anchor] = choice["anchors"]
            assert (anchor["kind"], anchor["fault_kind"], anchor["entry"]) == (
                "CONFIGURATION", "MISSING", None,
            )
            assert anchor["expected_spec"] == {"match": "ENTRY_PREFIX", "tokens": ["ip", "route-static"]}
            _reexpress_archived_locations(args)
            choice["reports"] = [mapping[ref] for ref in choice.pop("evaluations")]
            _flatten_archived_result(args)
            call["function"].update(name="save_diagnosis", arguments=dumps(_archived_save_args(args)))
            db.execute("DELETE FROM model_turns WHERE rowid IN (SELECT rowid FROM model_turns ORDER BY rowid LIMIT -1 OFFSET 68)")
            db.execute("UPDATE instances SET status='RUNNING',ready=1 WHERE capability=?", (actor,))
            db.execute("""
                UPDATE cases SET revision=?,payload=json_set(payload,'$.status','RUNNING','$.revision',?),limits=?
            """, (revision, revision, dumps(loads(limits) | {"deadline": time() + 60})))
    copytree(directory / "state.sqlite3.raw_outputs", tmp_path / "state.sqlite3.raw_outputs")
    store = SQLiteDomainStore(replay)
    roles = AgentRoleRegistry.from_package()
    with store.transaction(write=False) as tx:
        epochs = current_epochs(tx, case)
    from types import SimpleNamespace

    def archive_gateway(*_):
        return SimpleNamespace(replay_commands=lambda *args, **kwargs: ())

    hooks = runtime_hooks(check_output=validate_outputs, roles=roles, read_gateway=archive_gateway,  epochs=epochs,
                          allow_model_raw_output=True, store=store)
    rejected = await _play_sdk_turn(store, case, actor, roles, hooks, monkeypatch,
                                    "q37-proposal", {"tool_calls": [call]})
    assert rejected["reason_code"] == "DIAGNOSIS_BASIS_NOT_DELIVERED", rejected
    [issue] = rejected["detail"]
    assert issue["field_path"] == "sources[6]" and issue["repair"] == "Result"
    assert "not delivered" in issue["message"] and "current GDA" in issue["message"]
    assert "save_diagnosis" in issue["next_step"] and "finish_diagnosis.results" in issue["next_step"]
    with store.transaction(write=False) as tx:
        assert tx.get(case).status is CaseStatus.RUNNING
        assert not any(e["kind"] == "result_proposed" for e in tx.diagnosis_events(case))
