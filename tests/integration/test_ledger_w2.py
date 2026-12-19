"""Claim ownership and independent discovery through the production SDK, scheduler and journal."""

from collections import Counter

import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_diagnostic_ledger import COMMAND, actions, handoff, item, rows, topology, update
from test_runtime_evaluation import CASE, GDA, HVA, RECORD_SAMPLE, WAIT, inconclusive, proposal
from test_structural_assertions_k4 import SCOPING

from anthill.host import loop, runtime
from anthill.host.history import delivered_messages, formal_reports
from anthill.host.report_authority import current_reports
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.graph import load_task_graph
from anthill.reasoning.tools import recover_cognition


def claim(text, source="E1", **fields):
    return dict(statement=text, sources=[source], **fields)


def record(*claims, **fields):
    return "record_claims", dict(claims=list(claims), **fields)


def hypothesis(text, *sources, device="B"):
    return "record_hypotheses", {
        "hypotheses": [
            dict(mechanism=text, fault_targets=[device], sources=list(sources)),
        ]
    }


def request(target, *refs):
    return "request", dict(receiver=HVA, hypothesis=target, references=list(refs))


def save(target, *reports):
    name, args = proposal(target, list(reports))
    if not reports:
        args.pop("reports")
    args["locations"][0].update(device="B", object="B next hop")
    args["summary"] = "The selected next hop is down."
    return name, args


@pytest.mark.parametrize("invalidate", [None, "claim", "hypothesis"])
async def test_independent_discovery_and_result(tmp_path, monkeypatch, invalidate):
    store = SQLiteDomainStore(tmp_path / "workflow.db")
    turns, refs, bodies = Counter(), {}, []
    features = ["Security Policy", "NAT", "Routing", "PBR"]
    captures = {
        "B": {COMMAND: "B next hop down. Policy permits flow.\n"},
        "D": {COMMAND: "PBR selects B next hop.\n"},
    }
    gap = "B policy permits this flow. Return NAT remains unverified and could change the result."
    run, dispatch = runtime.run_case, loop.dispatch

    def interrupt(tx, case, turn, ordinal, **kwargs):
        if ordinal and tx.actions(case, turn)[0]["name"] == "inform":
            assert tx.active_request(case, tx.turn(case, turn)[0]) == "Q1"
            raise RuntimeError("after INFORM")
        return dispatch(tx, case, turn, ordinal, **kwargs)

    async def restart(store, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "dispatch", interrupt)
            with pytest.raises(RuntimeError, match="after INFORM"):
                await run(store, case, **kwargs)
        reopened = SQLiteDomainStore(store.path)
        with reopened.transaction(write=False) as tx:
            assert len(recover_cognition(tx, case)["T0"].claims) == 2
            assert set(tx.relations(case)) == {"Q1"}
            assert not list(formal_reports(tx, case))
            mid = actions(store, "inform")[0]["message_id"]
            assert mid not in dict(delivered_messages(tx, case, tx.execution(case)[0]))
        return await run(reopened, case, **kwargs | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)

    def respond(ctx):
        role = ctx["capability"]
        actor = ctx["instance_handle"]
        turns[actor] += 1
        n = turns[actor]
        view = ctx["projection"]
        feedback = view["feedback"]
        menu = {t["function"]["name"]: t["function"] for t in bodies[-1]["tools"]}
        assert ("record_claims" in menu) == (role == HVA)
        assert ("update_ledger" in menu) == (role == GDA)
        if role == SCOPING:
            return {
                1: [topology(), record(claim("Forbidden")), hypothesis("Forbidden.")],
                2: [query()],
                3: [handoff("B")],
            }[n]
        if role == HVA:
            [rid] = ctx["inbound"]
            assert len(rows(store)) == 5
            if rid == "Q1":
                if n == 1:
                    assert "E1" in view["material_refs"]
                    return [read(COMMAND, "D")]
                if n == 2:
                    return [("record_evidence", {"observation_id": "O2", "line_ranges": [[1, 1]]})]
                if n == 3:
                    return [
                        record(claim("B permits the flow."), claim("PBR redirects.", "E2")),
                    ]
                assert n == 4
                refs["c1"], refs["c2"] = feedback[0]["result"]["claims"]
                return [
                    (
                        "inform",
                        dict(
                            receiver=GDA,
                            references=[refs["c2"], "E2"],
                            note="PBR may redirect this flow. Check the next hop.",
                        ),
                    ),
                    (
                        "report",
                        dict(
                            request_id=rid,
                            references=[refs["c1"]],
                            coverage="PARTIAL",
                            verdict="PROVISIONAL",
                            reason=gap,
                        ),
                    ),
                    WAIT,
                ]
            if rid == "Q3":
                finding = (
                    claim("Revised device state.", revise=refs["own"])
                    if invalidate == "claim"
                    else claim("A separate observation.")
                )
                return [record(finding), inconclusive(rid, "No further conclusion."), WAIT]
            assert rid == "Q2"
            if n == 1:
                assert refs["c2"] in {r["version_ref"] for r in view["cognition"]["nodes"]}
                return [
                    record(claim("Invalid prefix"), claim("Wrong author", "E1", revise=refs["c2"])),
                    record(claim("Redirected traffic hits the down hop.", refs["c1"])),
                ]
            assert n == 2
            assert feedback[0]["reason_code"] == "COGNITION_EDIT_FORBIDDEN"
            [refs["own"]] = feedback[1]["result"]["claims"]
            return [
                (
                    "report",
                    dict(
                        request_id=rid,
                        references=[refs["own"]],
                        coverage="FULL_MECHANISM",
                        verdict="SUPPORTED",
                        reason="PBR selects the down hop.",
                    ),
                ),
                WAIT,
            ]
        if n == 1:
            assert rows(store) == [item(refs=[], note="")]
            return [update(*(item("B", f) for f in features)), read(COMMAND, "B")]
        if n == 2:
            return [RECORD_SAMPLE, record(claim("Not yet delivered."))]
        if n == 3:
            assert feedback[1]["outcome"] == "REJECTED"
            return [hypothesis("Security policy blocks the flow.", "E1")]
        if n == 4:
            refs["h1"] = feedback[0]["result"]["hypotheses"][0]
            return [
                save(refs["h1"]),
                request(refs["h1"], "E1"),
                WAIT,
            ]
        if n == 5:
            assert feedback[0]["reason_code"] == "RCA_INDEPENDENT_HVA_REPORT_REQUIRED", feedback
            messages = [e["message"] for e in ctx["events"] if "message" in e]
            assert [m["primitive"] for m in messages] == ["INFORM", "REPORT"]
            assert refs["c2"] in messages[0]["references"]
            assert messages[1]["reason"] == gap and messages[1]["coverage"] == "PARTIAL"
            assert {r["status"] for r in rows(store)} == {"PENDING"}
            return [
                record(claim("Foreign edit", revise=refs["c2"])),
                hypothesis("PBR directs the flow to the down hop.", refs["c2"], refs["c1"]),
            ]
        if n == 6:
            assert feedback[0]["outcome"] == "REJECTED"
            refs["h2"] = feedback[1]["result"]["hypotheses"][0]
            return [
                update(item("B", "PBR", "INVESTIGATING", refs=[refs["h2"], refs["c2"]])),
                save(refs["h2"]),
                request(refs["h2"], refs["c2"]),
                request(refs["h2"], "E1"),
                WAIT,
            ]
        if n == 7:
            assert feedback[0]["outcome"] == "EXECUTED"
            assert feedback[1]["reason_code"] == "RCA_INDEPENDENT_HVA_REPORT_REQUIRED"
            assert feedback[2]["outcome"] == "REJECTED"
            refs["report"] = ctx["events"][0]["message"]["message_id"]
            return [save(refs["h2"], refs["report"])]
        if n == 8:
            assert feedback[0]["result"] == "R1", feedback
            name, args = request(refs["h2"], "E1")
            return [(name, dict(args, instruction="Check for further observations.")), WAIT]
        if n == 9:
            if invalidate == "hypothesis":
                return [("revise_hypothesis", {"ref": refs["h2"], "mechanism": "New route."})]
            return [("finish_diagnosis", {"results": ["R1"]})]
        if n == 10 and invalidate == "hypothesis":
            new = feedback[0]["result"]["current"]
            assert new.endswith("@2")
            return [save(new, refs["report"])]
        if n == 11 and invalidate == "hypothesis":
            assert feedback[0]["reason_code"] == "RCA_REPORT_TARGET_MISMATCH"
            return [("finish_diagnosis", {"results": ["R1"]})]
        return [WAIT]

    result, _, reads = await run_captures(
        store,
        monkeypatch,
        respond,
        captures,
        root=SCOPING,
        submitted=bodies,
        question="D cannot reach B.",
    )
    assert (result.status == "COMPLETED") == (not invalidate)
    assert reads == [("B", COMMAND), ("D", COMMAND)]
    for name in ("record_claims", "record_hypotheses"):
        denied = actions(store, name)[0]
        assert denied["reason_code"] == "INVALID_ACTION"
        assert denied["detail"][0]["field_path"] == "function.name"
    assert len(actions(store, "inform")) == 1
    assert rows(store)[2]["refs"] == [refs["h2"], refs["c2"]]
    assert [a["outcome"] for a in actions(store, "finish_diagnosis")] == [
        "REJECTED" if invalidate else "ACCEPTED"
    ]
    assert [(r["feature"], r["status"]) for r in rows(store)] == [
        (None, "PENDING"),
        ("NAT", "PENDING"),
        ("PBR", "INVESTIGATING"),
        ("Routing", "PENDING"),
        ("Security Policy", "PENDING"),
    ]
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        owner = tx.execution(CASE)[0]
        graph = load_task_graph(tx, CASE, owner)
        assert graph and len(graph.claims) == (3 if invalidate == "claim" else 4)
        first, second, followup = list(formal_reports(tx, CASE))
        assert second["sender"] == followup["sender"]
        versions = (1, 2) if invalidate == "claim" else (1,)
        for version in versions:
            original = graph.claim_at(refs["own"].split("@")[0], version)
            assert original and original.producer.instance_handle == second["sender"]
        assert first["sender"] != second["sender"] and not tx.relations(CASE)
        assert [r["hypothesis"] for r in (first, second)] == [refs["h1"], refs["h2"]]
        extra = refs["c2"].split("@")[0]
        assert graph.claims[extra].producer.instance_handle == first["sender"]
        assert not any(
            e.source.ref == extra and e.target.ref == refs["h1"].split("@")[0]
            for e in graph.relations
        )
        live = current_reports(tx, CASE, owner, graph)
        assert ((refs["report"], refs["h2"]) in live) == (invalidate != "claim")


async def test_general_has_no_claim_tool_even_with_delivered_evidence(tmp_path, monkeypatch):
    from test_runtime_evaluation import append_observation, diagnose

    store = SQLiteDomainStore(tmp_path / "batches.db")
    bodies = []

    def respond(ctx):
        assert "record_claims" not in {t["function"]["name"] for t in bodies[-1]["tools"]}
        if len(bodies) == 1:
            append_observation(store)
            return [RECORD_SAMPLE]
        if len(bodies) == 2:
            assert "E1" in ctx["projection"]["material_refs"]
            return [
                record(claim("Closed.")),
                hypothesis("Closure.", "E1", device="EXAMPLE"),
            ]
        if len(bodies) == 3:
            assert ctx["projection"]["feedback"][0]["reason_code"] == "INVALID_ACTION"
            [edge] = ctx["projection"]["cognition"]["relations"]
            return [("retract_relation", {"relation_ref": edge["ref"], "reason": "Wrong basis."})]
        if len(bodies) == 4:
            assert ctx["projection"]["feedback"][0]["result"]["status"] == "RETRACTED"
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=bodies)
    with store.transaction(write=False) as tx:
        state = load_task_graph(tx, CASE, tx.execution(CASE)[0])
        assert state and not state.claims and len(state.retracted) == 1


async def test_claim_grant_follows_configured_tools(tmp_path, monkeypatch):
    from dataclasses import replace

    from test_runtime_evaluation import append_observation, diagnose

    from anthill.agents.registry import AgentRoleRegistry

    registry = AgentRoleRegistry.from_package()
    writer = replace(
        registry.get(GDA),
        definition_id="fixture.writer",
        tool_tags=("record_evidence", "record_claims", "save_diagnosis", "wait"),
    )
    roles = AgentRoleRegistry([*(registry.get(k) for k in registry.ids()), writer])
    store = SQLiteDomainStore(tmp_path / "configured.db")
    bodies = []

    def respond(ctx):
        menu = {tool["function"]["name"] for tool in bodies[-1]["tools"]}
        assert "record_claims" in menu and "record_hypotheses" not in menu
        if len(bodies) == 1:
            append_observation(store)
            return [RECORD_SAMPLE]
        if len(bodies) == 2:
            return [record(claim("Closed.")), hypothesis("Unavailable.", device="EXAMPLE")]
        return [WAIT]

    await diagnose(
        store, monkeypatch, respond, roles=roles, root=writer.definition_id, submitted=bodies
    )
    assert actions(store, "record_claims")[0]["outcome"] == "EXECUTED"
    assert actions(store, "record_hypotheses")[0]["reason_code"] == "INVALID_ACTION"
    with store.transaction(write=False) as tx:
        graph = load_task_graph(tx, CASE, tx.execution(CASE)[0])
        assert graph and not graph.hypothesis_refs
        [finding] = graph.claims.values()
        assert finding.producer.role == writer.definition_id


async def test_same_role_and_foreign_graph(tmp_path, monkeypatch):
    from anthill.host.instances import create_agent

    store = SQLiteDomainStore(tmp_path / "authors.db")
    turn, actors, refs = loop._turn, {}, {}

    async def provision(db, case, actor, row, roles, *args, **kwargs):
        if "h" in refs and not actors:
            with db.transaction() as tx:
                tx.add_task(case, "T1", ())
                for task in ("T0", "T1"):
                    actors[task] = create_agent(tx, case, roles.get(GDA), task_id=task).agent_id
        return await turn(db, case, actor, row, roles, *args, **kwargs)

    monkeypatch.setattr(loop, "_turn", provision)
    turns = Counter()

    def respond(ctx):
        actor = ctx["instance_handle"]
        turns[actor] += 1
        n = turns[actor]
        feedback = ctx["projection"]["feedback"]
        if ctx["capability"] == SCOPING:
            return {1: [topology()], 2: [query()], 3: [handoff("B")]}[n]
        if actor in actors.values():
            if n == 1:
                return [("inspect_evidence", {"ref": "E1"})]
            if n == 2:
                assert "E1" in ctx["projection"]["material_refs"]
                calls: list[tuple[str, dict]] = [
                    ("revise_hypothesis", {"ref": refs["h"], "mechanism": "Wrong author."})
                ]
                if actor == actors["T1"]:
                    calls.extend(
                        [
                            request(refs["h"]),
                            hypothesis("Same mechanism.", "E1"),
                            update(item("B", "NAT", note="other")),
                        ]
                    )
                return calls
            return [WAIT]
        if n == 1:
            return [read(COMMAND, "B"), update(item("B", "NAT", note="original"))]
        if n == 2:
            return [RECORD_SAMPLE]
        if n == 3:
            return [hypothesis("Same mechanism.", "E1")]
        if n == 4:
            refs["h"] = feedback[0]["result"]["hypotheses"][0]
            return [query()]
        return [WAIT]

    await run_captures(
        store,
        monkeypatch,
        respond,
        {"B": {COMMAND: "B down."}},
        root=SCOPING,
        question="A cannot reach B.",
    )
    assert rows(store)[1]["note"] == "original"
    assert rows(store, "T1")[1]["note"] == "other"
    edits = actions(store, "revise_hypothesis")
    assert {a["actor"] for a in edits} == set(actors.values())
    assert all(a["outcome"] == "REJECTED" for a in edits)
    assert actions(store, "request")[0]["outcome"] == "REJECTED"
    with store.transaction(write=False) as tx:
        for task in actors:
            graph = load_task_graph(tx, CASE, actors[task])
            assert graph and set(graph.communication_ids()) == {"H1"}
            assert not graph.claims
        assert not tx.relations(CASE)


async def test_scoping_expansion_requires_explicit_ledger_update(tmp_path, monkeypatch):
    from test_structural_assertions_k4 import record_nodes

    store = SQLiteDomainStore(tmp_path / "expansion.db")
    turns = Counter()

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == SCOPING:
            if n in (1, 4):
                device = "B" if n == 1 else "F"
                return [
                    record_nodes(
                        ["task:question"],
                        dict(id=device, type="device"),
                        basis="unresolved",
                        note="Check endpoint.",
                    )
                ]
            if n in (2, 5):
                return [query()]
            if n == 3:
                return [handoff("B")]
            return [("report", dict(request_id="Q1", references=["F"])), WAIT]
        if n == 1:
            return [
                update(item("F")),
                ("request", dict(receiver=SCOPING, instruction="Locate endpoint F.")),
                WAIT,
            ]
        if n == 2:
            assert ctx["events"][0]["message"]["primitive"] == "REPORT"
            assert rows(store) == [item(refs=[], note="")]
            return [update(item("F", "Routing"))]
        return [WAIT]

    await run_captures(
        store,
        monkeypatch,
        respond,
        {d: {COMMAND: d} for d in "BF"},
        root=SCOPING,
        question="B cannot reach F.",
    )
    assert [e["outcome"] for e in actions(store)] == ["REJECTED", "EXECUTED"]
    assert rows(store)[1:] == [item("F", refs=[], note=""), item("F", "Routing", refs=[], note="")]
