"""Provision two tasks offline. All turns use the production scheduler and tools."""

from collections import Counter

import pytest
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import (
    CASE,
    GDA,
    HVA,
    RECORD_SAMPLE,
    WAIT,
    append_observation,
    diagnose,
    proposal,
)

from anthill.context.capacity import Measurement
from anthill.context.checkpoint import checkpoint
from anthill.context.working_set_facts import read_attempts
from anthill.contracts.errors import ContractViolation
from anthill.host import loop, runtime
from anthill.host.budget import BudgetResource
from anthill.host.history import formal_reports, material_delivered
from anthill.host.instances import create_agent
from anthill.host.report_authority import current_reports
from anthill.infrastructure.diagnosis_graph_export import load_snapshot
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.graph import load_task_graph, resolve_target
from anthill.reasoning.tools import recover_cognition
from anthill.trace_replay.runtime import build_runtime


async def test_two_tasks_four_verifiers_share_facts_only(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "tasks.db")
    run = runtime.run_case
    owners, targets, reports = {}, {}, {}
    submitted = []
    counts, menus, claims = Counter(), [], {}
    turn, prepare = loop._turn, loop.prepare

    def measure_one(tx, case, actor, context, project, measure, **kwargs):
        if (
            counts[actor] == 1
            and context["capability"] == HVA
            and tx.message(case, "Q1")["receiver"] == actor
        ):

            def pressure(view):
                tokens = 1200 if "sample state closed" in str(view) else 500
                return Measurement(tokens, len(str(view)), 1100, 1000, 99999, "test")

            measure = pressure
        return prepare(tx, case, actor, context, project, measure, **kwargs)

    monkeypatch.setattr(loop, "prepare", measure_one)

    async def provision(store, case, **kwargs):
        with store.transaction() as tx:
            root = tx.execution(case)[0]
            owners["T0"] = root
            before = tx.budget(case)
            tx.add_task(case, "T1", ())
            other = create_agent(tx, case, kwargs["roles"].get(GDA), task_id="T1")
            owners["T1"] = other.agent_id
            assert tx.execution(case)[0] == root and tx.budget(case) == before
        append_observation(store)

        async def interrupt(db, cid, actor, row, *args, **options):
            if len(claims) == 4 and sum(counts.values()) == 12:
                raise RuntimeError("pause before reports")
            return await turn(db, cid, actor, row, *args, **options)

        with monkeypatch.context() as fault:
            fault.setattr(loop, "_turn", interrupt)
            with pytest.raises(RuntimeError, match="pause before reports"):
                await run(store, case, **kwargs)
        reopened = SQLiteDomainStore(store.path)
        runtime.recovery_state(reopened, case, execute=False)
        with reopened.transaction(write=False) as tx:
            assert len(tx.relations(case)) == 4
            first = tx.message(case, "Q1")["receiver"]
            # Only the second submission of this verifier is constrained.
            requests = read_attempts(tx, case, first)
            [short] = requests[1].actual.spans
            assert (short.source.observation_id, short.start, short.end) == ("O1", 0, 18)
            for worker in claims:
                if worker != first:
                    [full] = read_attempts(tx, case, worker)[1].actual.spans
                    assert (full.source, full.start, full.end) == (short.source, 0, 19)
            assert all("exits" not in checkpoint(tx, case, worker) for worker in claims)
        kwargs["recover"] = True
        return await run(reopened, case, **kwargs)

    monkeypatch.setattr(runtime, "run_case", provision)

    def respond(ctx):
        actor = ctx["instance_handle"]
        counts[actor] += 1
        n = counts[actor]
        with store.transaction(write=False) as tx:
            row = tx.instances(CASE)[actor]
            task = row["task_id"]
            graphs = recover_cognition(tx, CASE)
        foreign = "T1" if task == "T0" else "T0"
        root = actor == owners["T0"]
        assert all(
            not {"agent_id", "task_id"}
            & tool["function"]["parameters"].get("properties", {}).keys()
            for tool in submitted[-1]["tools"]
        )
        assert ("finish_diagnosis" in menus[-1]) == root
        assert ("save_diagnosis" in menus[-1]) == root
        assert "record_topology" not in menus[-1]
        view = ctx["projection"]
        feedback = view["feedback"]
        graph = view["cognition"]
        assert all(foreign not in str(node.get("statement", "")) for node in graph["nodes"])
        if ctx["capability"] == HVA:
            [rid] = ctx["inbound"]
            if n == 1:
                [message] = [e["message"] for e in ctx["events"]]
                assert message["sender"] == owners[task]
                short_id = message["hypothesis"].partition("@")[0]
                assert row["hypothesis_id"] == graphs[task].communication_ids()[short_id]
                assert message["hypothesis"] in targets[task]
                assert "E1" in view["material_refs"]
                return [
                    (
                        "record_claims",
                        {
                            "claims": [
                                {"statement": f"Observed closure {task} {rid}.", "sources": ["E1"]},
                            ]
                        },
                    )
                ]
            if n == 2:
                [claims[actor]] = feedback[0]["result"]["claims"]
                [other] = [
                    node
                    for node in graph["nodes"]
                    if node["ref"].startswith("C") and node["version_ref"] != claims[actor]
                ]
                return [
                    (
                        "record_claims",
                        {
                            "claims": [
                                {
                                    "revise": other["version_ref"],
                                    "statement": "Attempted edit.",
                                    "sources": ["E1"],
                                }
                            ]
                        },
                    )
                ]
            assert n == 3 and feedback[0]["reason_code"] == "COGNITION_EDIT_FORBIDDEN", feedback
            claim = claims[actor]
            assert {r["version_ref"] for r in graph["nodes"]} == set(targets[task]) | {
                r["version_ref"] for r in graph["nodes"] if r["ref"].startswith("C")
            }
            return [
                ("inform", {"receiver": GDA, "note": f"Additional finding {task}."}),
                (
                    "report",
                    {
                        "request_id": rid,
                        "references": [claim],
                        "coverage": "FULL_MECHANISM",
                        "verdict": "SUPPORTED",
                        "reason": "The observed state blocks the path.",
                    },
                ),
                WAIT,
            ]
        assert ctx["capability"] == GDA
        if n == 1:
            assert not graph["nodes"]
            return [hypotheses(2), RECORD_SAMPLE]
        if n == 2:
            targets[task] = feedback[0]["result"]["hypotheses"]
            assert feedback[1]["result"]["evidence_refs"] == ["E1"]
            return [
                ("request", {**request(h, "Verify.")[1], "references": ["E1"]})
                for h in ("H1", "H2")
            ] + [WAIT]
        if n == 3:
            messages = [e["message"] for e in ctx["events"]]
            assert [m["note"] for m in messages if m["primitive"] == "INFORM"] == [
                f"Additional finding {task}."
            ] * 2
            reviews = [m for m in messages if m["primitive"] == "REPORT"]
            assert [m["hypothesis"] for m in reviews] == targets[task]
            assert all(m["receiver"] == actor for m in messages)
            reports[task] = [m["message_id"] for m in reviews]
            assert len(graph["nodes"]) == 4 and len(graph["relations"]) == 2
            assert {r["version_ref"] for r in view["diagnostic_hypotheses"]} == set(targets[task])
            assert targets[task] == targets[foreign] == ["H1@1", "H2@1"]
            other = graphs[foreign].communication_ids()
            assert not {ref + "@1" for ref in other.values()} & set(view["material_refs"])
            foreign_pin = other["H1"] + "@1"
            actions = [
                request(foreign_pin, "Foreign target."),
                ("recall_context", {"purpose": "Recheck prior findings.", "ref": foreign_pin}),
                ("retract_relation", {"relation_ref": "rel:1", "reason": "Not my edge."}),
            ]
            if not root:
                actions += [("finish_diagnosis", {"results": ["R1"]})]
            return actions
        if n == 4:
            assert [e["reason_code"] for e in feedback[:3]] == [
                "REQUEST_TARGET_UNAVAILABLE",
                "RECALL_UNAVAILABLE",
                "RELATION_OWNER_REQUIRED",
            ], feedback
            if not root:
                assert feedback[3]["outcome"] == "REJECTED"
                return [WAIT]
            return [
                proposal(targets[task][0], reports[foreign]),
                proposal(targets[task][0], reports[task][:1]),
            ]
        assert root and n == 5, feedback
        assert feedback[0]["outcome"] == "REJECTED" and feedback[1]["result"] == "R1", feedback
        return [("finish_diagnosis", {"results": ["R1"]})]

    result, wires = await diagnose(store, monkeypatch, respond, menus=menus, submitted=submitted)
    assert result.status == "COMPLETED"
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        rows = tx.instances(CASE)
        assert len(rows) == 6 and all(row["status"] == "DONE" for row in rows.values())
        assert not tx.relations(CASE) and len(list(formal_reports(tx, CASE))) == 4
        assert len(tx.spans(CASE, limit=-1)) == 1
        assert tx.budget(CASE)[1].used[BudgetResource.LLM_CALL] == len(wires)
        assert tx.saved_result(CASE, "R1")["task_id"] == "T0"
        graphs = recover_cognition(tx, CASE)
        assert set(graphs) == set(owners)
        for key, row in rows.items():
            task = row["task_id"]
            other = "T1" if task == "T0" else "T0"
            state = load_task_graph(tx, CASE, key)
            assert state.task_id == task and state.claims == graphs[task].claims
            assert set(state.communication_ids()) == {"C1", "C2", "H1", "H2"}
            assert not state.retracted
            assert {edge.source.ref for edge in state.relations} == {"E1"}
            assert "E1" in material_delivered(tx, CASE, key)
            foreign_target = graphs[other].communication_ids()["H1"] + "@1"
            assert resolve_target(tx, CASE, key, foreign_target) is None
            assert (
                resolve_target(tx, CASE, key, graphs[other].communication_ids()["C1"] + "@1")
                is None
            )
            with pytest.raises(ContractViolation, match="REPORT_TASK_MISMATCH"):
                current_reports(tx, CASE, key, graphs[other])
        assert not set(graphs["T0"].claims) & set(graphs["T1"].claims)
    trace = build_runtime(store.path, CASE)
    updates = [e for e in trace["events"] if e["kind"] == "cognition_committed"]
    assert {e["agent"] for e in updates} == set(rows)
    for event in updates:
        assert event["changes"]
        assert {c["task_id"] for c in event["changes"]} == {rows[event["agent"]]["task_id"]}
    snapshot = load_snapshot(store.path, CASE)
    assert snapshot["task_scope"]["task_id"] == "T0"
    assert [m["message_id"] for m in snapshot["verification_reports"]] == reports["T0"]
    assert {n["ref"] for n in snapshot["cognition_graph"]["nodes"]} == {
        "E1",
        *graphs["T0"].communication_ids().values(),
    }


def test_equal_canonical_refs_in_separate_tasks_and_misfiled_event(tmp_path):
    from test_communication_runtime import create

    from anthill.agents.registry import AgentRoleRegistry
    from anthill.reasoning.records import CognitionCommit, Hypothesis, Producer

    store = SQLiteDomainStore(tmp_path / "collision.db")
    create(store, CASE)
    roles = AgentRoleRegistry.from_package()
    workers = {}
    with store.transaction() as tx:
        for task in ("first", "second"):
            tx.add_task(CASE, task, ())
            author = create_agent(tx, CASE, roles.get(GDA), task_id=task)
            workers[task] = create_agent(
                tx, CASE, roles.get(HVA), task_id=task, hypothesis_id="hyp:same"
            )
            producer = Producer(role=GDA, instance_handle=author.agent_id)
            tx.claim_turn(CASE, author.agent_id, task)
            tx.save_reply(CASE, task, {"tool_calls": [{"id": "call"}]})
            commit = CognitionCommit(
                case_id=CASE,
                invocation=task,
                tool_call_id="call",
                request_digest=task,
                producer=producer,
                hypotheses=(
                    Hypothesis(
                        ref="hyp:same",
                        version=1,
                        producer=producer,
                        mechanism=task,
                        fault_targets=("EXAMPLE",),
                    ),
                ),
            )
            tx.record(
                CASE,
                kind="cognition_committed",
                task_id=task,
                payload=commit.model_dump(mode="json"),
            )
            tx.end_turn(CASE, task)
        assert workers["first"].agent_id != workers["second"].agent_id
        assert len(recover_cognition(tx, CASE)) == 2
        for task, worker in workers.items():
            state = load_task_graph(tx, CASE, worker.agent_id)
            assert state.hypothesis(state.communication_ids()["H1"]).mechanism == task
        with pytest.raises(ContractViolation, match="COGNITION_PRODUCER_MISMATCH"), tx.savepoint():
            tx.record(
                CASE,
                kind="cognition_committed",
                task_id="first",
                payload=commit.model_dump(mode="json"),
            )
            recover_cognition(tx, CASE)
        assert len(tx.cognition_events(CASE, "first")) == 1


async def test_verifier_can_recall_scoping_after_handoff(tmp_path, monkeypatch):
    from test_runtime_evaluation import inconclusive

    from anthill.host.history import SCOPING

    store = SQLiteDomainStore(tmp_path / "followup.db")
    counts, scoping = Counter(), set()

    def respond(ctx):
        role = ctx["capability"]
        counts[role] += 1
        if role == SCOPING:
            scoping.add(ctx["instance_handle"])
            assert "cognition" not in ctx["projection"]
            if not ctx["inbound"]:
                return [("handoff", {"receiver": GDA, "references": []})]
            assert ctx["inbound"] == ["Q2"] and ctx["owner"] != ctx["instance_handle"]
            assert ctx["projection"]["feedback"][0]["name"] == "handoff"
            return [("report", {"request_id": "Q2", "reason": "No physical link observed."}), WAIT]
        if role == HVA:
            assert ctx["inbound"] == ["Q1"]
            if counts[role] == 1:
                return [
                    ("request", {"receiver": SCOPING, "instruction": "Check the physical link."}),
                    WAIT,
                ]
            assert ctx["events"][0]["message"]["request_id"] == "Q2"
            return [inconclusive("Q1", "No link data."), WAIT]
        if counts[role] == 1:
            return [hypotheses(1)]
        if counts[role] == 2:
            return [request("H1", "Check path."), WAIT]
        if counts[role] == 3:
            assert ctx["events"][0]["message"]["request_id"] == "Q1"
            return [("save_diagnosis", {"kind": "ABSTAIN", "reason": "No link data."})]
        return [("finish_diagnosis", {"results": ["R1"]})]

    result, _ = await diagnose(store, monkeypatch, respond, root=SCOPING)
    assert result.status == "ABSTAINED" and len(scoping) == 1
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 1 and not tx.relations(CASE)
        assert tx.message(CASE, "Q2")["receiver"] in scoping
        assert tx.message(CASE, "Q2")["sender"] == tx.message(CASE, "Q1")["receiver"]
