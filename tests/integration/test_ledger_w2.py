"""Claim ownership and independent discovery through the production SDK, scheduler and journal."""

from collections import Counter

import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_diagnostic_ledger import COMMAND, actions, handoff, item, rows, topology, update
from test_runtime_evaluation import (
    CASE, GDA, HVA, RECORD_SAMPLE, WAIT, feedback_from_wire, inconclusive, proposal, stored_pin,
)
from test_structural_assertions_k4 import SCOPING

from anthill.agents.registry import AgentRoleRegistry
from anthill.host import loop, runtime
from anthill.host.history import delivered_messages, delivery_receipt, formal_reports
from anthill.host.report_authority import current_reports
from anthill.infrastructure.diagnosis_trace import terminal_ledger
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.graph import load_task_graph
from anthill.reasoning.tools import recover_cognition


def claim(text, source="E1", **fields):
    if "revise" in fields:
        fields["ref"] = fields.pop("revise")
    return dict(statement=text, sources=[source], **fields)


def record(*claims, **fields):
    return "update_claim", dict(claims=list(claims), **fields)


def hypothesis(text, *sources, device="B"):
    return "update_hypothesis", {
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


@pytest.mark.parametrize(
    "invalidate,multi", [(None, False), ("claim", False), ("hypothesis", False), (None, True)]
)
async def test_independent_discovery_and_result(tmp_path, monkeypatch, invalidate, multi):
    roles = AgentRoleRegistry.from_package()
    store = SQLiteDomainStore(tmp_path / "workflow.db")
    turns, refs, bodies = Counter(), {}, []
    features = ["Security Policy", "NAT", "Routing", "PBR"]
    captures = {
        **{device: {COMMAND: "unused"} for device in "AE"},
        "C": {COMMAND: "Return port disabled. Peer unreachable.\n"},
        "B": {COMMAND: "B next hop down. Policy permits flow.\n"},
        "D": {COMMAND: "PBR selects B next hop.\n"},
    }
    question = "A cannot reach E. Check the outbound path via B."
    instruction = "Check PBR next hop. Return NAT remains unverified."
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

    before_close = []

    def resolve_coverage():
        return update(
            item("B", None, "INVESTIGATED", refs=["E1"], note="B next hop down."),
            item("B", "PBR", "INVESTIGATED", note="D directs traffic to B."),
            item("B", "Routing", "INVESTIGATED", refs=[refs["c2"]], note="PBR selects B."),
            item("B", "NAT", "IRRELEVANT", refs=["E1", refs["c2"]],
                 note="Return NAT cannot cause the observed outbound next-hop outage."),
            item("B", "Security Policy", "INVESTIGATED", refs=["E1"], note="Flow permitted."),
            (item("C", None, "INVESTIGATED", refs=["E3"], note="Return port disabled.")
             if multi else item("C", None, "IRRELEVANT", note="Only outbound path requested.")),
            item("D", None, "INVESTIGATED", refs=[refs["c2"]], note="D redirects to B."),
        )

    def assert_resolved_coverage():
        c2 = stored_pin(store, refs["c2"])
        h2 = stored_pin(store, refs["h2"])
        assert rows(store) == [
            item("B", None, "INVESTIGATED", refs=["E1"], note="B next hop down."),
            item("B", "NAT", "IRRELEVANT", refs=["E1", c2],
                 note="Return NAT cannot cause the observed outbound next-hop outage."),
            item("B", "PBR", "INVESTIGATED", refs=[h2, c2], note="D directs traffic to B."),
            item("B", "Routing", "INVESTIGATED", refs=[c2], note="PBR selects B."),
            item("B", "Security Policy", "INVESTIGATED", refs=["E1"], note="Flow permitted."),
            (item("C", None, "INVESTIGATED", refs=["E3"], note="Return port disabled.")
             if multi else item("C", None, "IRRELEVANT", refs=[], note="Only outbound path requested.")),
            item("D", None, "INVESTIGATED", refs=[c2], note="D redirects to B."),
        ]

    def respond(ctx):
        role = ctx["capability"]
        actor = ctx["instance_handle"]
        turns[actor] += 1
        n = turns[actor]
        view = ctx["projection"]
        feedback = feedback_from_wire(ctx, bodies[-1])
        menu = {t["function"]["name"]: t["function"] for t in bodies[-1]["tools"]}
        assert bodies[-1]["messages"][0] == {
            "role": "system",
            "content": roles.get(role).instructions,
        }
        assert {"record_evidence", "query_topology", "read_cli"} <= menu.keys()
        assert ("update_claim" in menu) == (role == HVA)
        assert ("update_ledger" in menu) == (role == GDA)
        ledger = view.get("diagnostic_ledger")
        if role == SCOPING:
            assert {"record_topology", "correct_topology", "handoff"} <= menu.keys()
            assert not {"update_hypothesis", "save_diagnosis"} & menu.keys()
            assert ledger is None
            return {
                1: [topology(), record(claim("Forbidden")), hypothesis("Forbidden.")],
                2: [query()],
                3: [handoff("B", "C", "D")],
            }[n]
        if role == HVA:
            assert {"report", "inform"} <= menu.keys()
            assert not {"update_hypothesis", "save_diagnosis"} & menu.keys()
            [rid] = ctx["inbound"]
            assert len(rows(store)) == 7
            assert ctx["task"] == question
            assert set(ctx["readable_devices"]) == set("ABCDE")
            assert "excluded_fault_targets" in ctx
            assert "owner-only" not in str(bodies[-1])
            if rid == "Q1":
                assert ledger == [{"device": "B", "status": "PENDING"}]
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
                refs["c1"], refs["c2"] = feedback[0]["claims"]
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
                            verdict="REFUTED" if multi else "PROVISIONAL",
                            reason=gap,
                        ),
                    ),
                    WAIT,
                ]
            if rid == "Q4":
                assert multi
                if n == 1:
                    assert ctx["events"][0]["message"]["hypothesis"] == refs["h3"]
                    assert any(e["text"] == captures["C"][COMMAND] for e in view["evidence_bodies"])
                    return [record(claim("C return port disabled.", "E3"))]
                assert n == 2
                return [
                    (
                        "report",
                        dict(
                            request_id=rid,
                            references=feedback[0]["claims"],
                            coverage="FULL_MECHANISM",
                            verdict="SUPPORTED",
                            reason="The disabled port independently prevents return traffic.",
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
                message = ctx["events"][0]["message"]
                assert message["hypothesis"] == refs["h2"] and message["instruction"] == instruction
                nodes = {r["version_ref"]: r for r in view["cognition"]["nodes"]}
                assert nodes[refs["c2"]]["statement"] == "PBR redirects."
                assert nodes[refs["h2"]]["mechanism"] == "PBR directs the flow to the down hop."
                assert any(
                    edge["source"]["ref"] == "E2" and edge["target"]["ref"] + "@1" == refs["c2"]
                    for edge in view["cognition"]["relations"]
                )
                assert {row["device"] for row in ledger} == {"B", "D"}
                b_ledger = next(row for row in ledger if row["device"] == "B")
                assert b_ledger["features"] == [{"feature": "PBR", "status": "INVESTIGATING"}]
                assert "E2" in view["material_refs"]
                span = next(e for e in view["evidence_bodies"] if e["material_ref"] == "E2")
                assert span["text"] == captures["D"][COMMAND] and span["byte_range"] == [0, 24]
                assert not any(m["role"] == "tool" for m in bodies[-1]["messages"])
                return [
                    record(claim("Invalid prefix"), claim("Wrong author", "E1", revise=refs["c2"])),
                    record(claim("Redirected traffic hits the down hop.", refs["c1"])),
                ]
            assert n == 2
            assert feedback[0]["status"] == "FAILED"
            assert feedback[0]["errors"][0]["path"] == "claims[1].ref"
            assert "you produced" in feedback[0]["errors"][0]["message"]
            [refs["own"]] = feedback[1]["claims"]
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
        assert {
            "update_hypothesis",
            "save_diagnosis",
            "finish_diagnosis",
            "request",
        } <= menu.keys()
        assert {row["device"] for row in ledger} == {"B", "C", "D"}
        if n == 1:
            assert ledger == [{"device": d, "status": "PENDING"} for d in "BCD"]
            assert rows(store) == [item(d, refs=[], note="") for d in "BCD"]
            return [update(*(item("B", f) for f in features)), read(COMMAND, "B")]
        b_ledger = next(row for row in ledger if row["device"] == "B")
        progress = {f["feature"]: f for f in b_ledger["features"]}
        assert set(progress) == set(features)
        if n == 2:
            assert all(f["status"] == "PENDING" for f in progress.values())
            return [RECORD_SAMPLE, record(claim("Not yet delivered."))]
        if n == 3:
            assert feedback[1]["status"] == "FAILED" and feedback[1]["errors"][0]["path"] == "function.name"
            return [hypothesis("Security policy blocks the flow.", "E1")]
        if n == 4:
            refs["h1"] = feedback[0]["hypotheses"][0]["ref"]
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
            assert messages[1]["verdict"] == ("REFUTED" if multi else "PROVISIONAL")
            assert {r["status"] for r in rows(store)} == {"PENDING"}
            return [
                record(claim("Foreign edit", revise=refs["c2"])),
                hypothesis("PBR directs the flow to the down hop.", refs["c2"], refs["c1"]),
            ]
        if n == 6:
            assert feedback[0]["status"] == "FAILED" and feedback[0]["errors"][0]["path"] == "function.name"
            refs["h2"] = feedback[1]["hypotheses"][0]["ref"]
            return [
                update(
                    item("B", "PBR", "INVESTIGATING", refs=[refs["h2"], refs["c2"]]),
                    item(
                        "B", "Security Policy", "INVESTIGATING",
                        refs=[refs["h1"]], note="owner-only"
                    ),
                ),
                save(refs["h2"]),
                request(refs["h2"], refs["c2"]),
                ("request", dict(request(refs["h2"], "E1")[1], instruction=instruction)),
                WAIT,
            ]
        if n == 7:
            assert feedback[0]["status"] == "UPDATED"
            assert feedback[1]["reason_code"] == "RCA_INDEPENDENT_HVA_REPORT_REQUIRED"
            assert feedback[2]["outcome"] == "REJECTED"
            refs["report"] = ctx["events"][0]["message"]["message_id"]
            return [save(refs["h2"], refs["report"])]
        if n == 8:
            assert feedback[0]["result"] == "R1", feedback
            assert progress["NAT"]["status"] == progress["Routing"]["status"] == "PENDING"
            assert progress["Security Policy"]["note"] == "owner-only"
            assert next(row for row in ledger if row["device"] == "C")["status"] == "PENDING"
            name, args = request(refs["h2"], "E1")
            return [
                update(item("B", "Security Policy", "PENDING", refs=[], note="")),
                (name, dict(args, instruction="Check for further observations.")),
                WAIT,
            ]
        if multi and n >= 9:
            if n == 9:
                # An interface sample cannot establish that required translation is absent.
                return [
                    update(item("B", "NAT", note="Translation needed? Sample insufficient.")),
                    read(COMMAND, "C"),
                ]
            if n == 16:
                assert feedback[0]["status"] == "UPDATED"
                assert_resolved_coverage()
                return [("finish_diagnosis", {"results": ["R1", "R2"]})]
            assert progress["NAT"]["status"] == "PENDING"
            if n == 10:
                return [("record_evidence", {"observation_id": "O3", "line_ranges": [[1, 1]]})]
            if n == 11:
                return [hypothesis("Disabled port blocks the return path.", "E3", device="C")]
            if n == 12:
                refs["h3"] = feedback[0]["hypotheses"][0]["ref"]
                return [request(refs["h3"], "E3"), WAIT]
            if n == 13:
                report = ctx["events"][0]["message"]
                assert report["hypothesis"] == refs["h3"]
                name, args = proposal(refs["h3"], [report["message_id"]])
                args["locations"][0].update(device="C", object="return port", sources=["E3"])
                args.update(
                    summary="Disabled return port.",
                    sources=["E3"],
                    explains=[dict(symptom="symptom-1", reason=report["reason"])],
                )
                return [(name, args)]
            assert n in (14, 15)
            if n == 14:
                assert feedback[0]["result"] == "R2", feedback
            else:
                assert feedback[0]["reason_code"] == "COVERAGE_REVIEW"
                assert item("B", "NAT") in ctx["events"][0]["system"]["open_items"]
                return [resolve_coverage()]
            return [("finish_diagnosis", {"results": ["R1", "R2"]})]
        if n == 9:
            before_close.extend(rows(store))
            assert progress["Security Policy"] == {
                "feature": "Security Policy",
                "status": "PENDING",
            }
            close = ("finish_diagnosis", {"results": ["R1"]})
            return [close] if invalidate == "claim" else [close, WAIT, close]
        if n == 10 and invalidate != "claim":
            assert not ctx["events"]
            assert feedback[0]["reason_code"] == feedback[2]["reason_code"] == (
                "FINISH_SEPARATE_TURN_REQUIRED"
            )
            return [("finish_diagnosis", {"results": ["R1"]})]
        if n == 11 and invalidate != "claim":
            review = next(e["system"] for e in ctx["events"] if "system" in e)
            assert review["kind"] == "coverage_review"
            assert item("B", "PBR", "INVESTIGATING") in review["open_items"]
            assert item("B", "NAT") in review["open_items"]
            assert progress["Routing"]["status"] == "PENDING"
            assert feedback[0]["reason_code"] == "COVERAGE_REVIEW"
            if invalidate == "hypothesis":
                return [("update_hypothesis", {"hypotheses": [{"ref": refs["h2"], "mechanism": "New route."}]})]
            return [resolve_coverage()]
        if n == 12 and not invalidate:
            assert feedback[0]["status"] == "UPDATED"
            assert_resolved_coverage()
            return [("finish_diagnosis", {"results": ["R1"]})]
        if n == 12 and invalidate == "hypothesis":
            new = feedback[0]["hypotheses"][0]["ref"]
            assert new.endswith("@2")
            return [save(new, refs["report"])]
        if n == 13 and invalidate == "hypothesis":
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
        question=question,
    )
    for key in ("h1", "h2", "h3", "c2", "own"):
        if key in refs:
            refs[key] = stored_pin(store, refs[key])
    assert (result.status == "COMPLETED") == (not invalidate)
    assert reads == [(device, COMMAND) for device in ("BDC" if multi else "BD")]
    if not invalidate:
        assert all(r["status"] in {"INVESTIGATED", "IRRELEVANT"} for r in rows(store))
    if multi:
        assert [a["outcome"] for a in actions(store, "finish_diagnosis")] == [
            "REJECTED",
            "ACCEPTED",
        ]
        with store.transaction(write=False) as tx:
            audit = terminal_ledger(tx, CASE)
            assert (
                audit and audit["results"] == ["R1", "R2"] and audit["tasks"]["T0"] == rows(store)
            )
            first, second, followup, third = list(formal_reports(tx, CASE))
            assert len({r["sender"] for r in (first, second, third)}) == 3
            assert followup["sender"] == second["sender"]
            assert [r["hypothesis"] for r in (second, third)] == [refs["h2"], refs["h3"]]
        # Peer unreachability is a consequence in this fixture, not a third fault.
        assert result.diagnosis_result is not None
        assert [
            (loc.device, loc.object) for r in result.diagnosis_result.results for loc in r.locations
        ] == [("B", "B next hop"), ("C", "return port")]
        return
    for name in ("update_claim", "update_hypothesis"):
        denied = actions(store, name)[0]
        assert denied["reason_code"] == "TOOL_NOT_EXPOSED"
        assert denied["feedback"]["errors"][0]["path"] == "function.name"
    assert len(actions(store, "inform")) == 1
    assert rows(store)[2]["refs"] == [refs["h2"], refs["c2"]]
    attempts = actions(store, "finish_diagnosis")
    expected = [] if invalidate == "claim" else ["REJECTED"] * 3
    assert [a["outcome"] for a in attempts] == expected + ["REJECTED" if invalidate else "ACCEPTED"]
    if invalidate:
        assert attempts[-1]["reason_code"] not in {"COVERAGE_REVIEW", "REVIEW_PENDING"}
    assert before_close[4] == item("B", "Security Policy", refs=[], note="")
    assert [(r["feature"], r["status"]) for r in before_close if r["device"] == "B"] == [
        (None, "PENDING"),
        ("NAT", "PENDING"),
        ("PBR", "INVESTIGATING"),
        ("Routing", "PENDING"),
        ("Security Policy", "PENDING"),
    ]
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        owner = tx.execution(CASE)[0]
        assert owner is not None
        if not invalidate:
            audit = terminal_ledger(tx, CASE)
            assert audit and audit["results"] == ["R1"] and audit["tasks"]["T0"] == rows(store)
        graph = load_task_graph(tx, CASE, owner)
        assert graph and len(graph.claims) == (3 if invalidate == "claim" else 4)
        first, second, followup = list(formal_reports(tx, CASE))
        assert second["sender"] == followup["sender"]
        receipts = {delivery_receipt(tx, CASE, r["sender"], "E2") for r in (first, second)}
        assert len(receipts) == 2 and None not in receipts
        assert not delivery_receipt(tx, CASE, owner, "E2")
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
        assert "update_claim" not in {t["function"]["name"] for t in bodies[-1]["tools"]}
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
            denied = feedback_from_wire(ctx, bodies[-1])[0]
            assert denied["status"] == "FAILED" and denied["errors"][0]["path"] == "function.name"
            [edge] = ctx["projection"]["cognition"]["relations"]
            return [("retract_relation", {"relation_ref": edge["ref"], "reason": "Wrong basis."})]
        if len(bodies) == 4:
            assert feedback_from_wire(ctx, bodies[-1])[0]["status"] == "RETRACTED"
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
        tool_tags=("record_evidence", "update_claim", "save_diagnosis", "wait"),
    )
    roles = AgentRoleRegistry([*(registry.get(k) for k in registry.ids()), writer])
    store = SQLiteDomainStore(tmp_path / "configured.db")
    bodies = []

    def respond(ctx):
        menu = {tool["function"]["name"] for tool in bodies[-1]["tools"]}
        assert "update_claim" in menu and "update_hypothesis" not in menu
        if len(bodies) == 1:
            append_observation(store)
            return [RECORD_SAMPLE]
        if len(bodies) == 2:
            return [record(claim("Closed.")), hypothesis("Unavailable.", device="EXAMPLE")]
        return [WAIT]

    await diagnose(
        store, monkeypatch, respond, roles=roles, root=writer.definition_id, submitted=bodies
    )
    assert actions(store, "update_claim")[0]["outcome"] == "EXECUTED"
    assert actions(store, "update_hypothesis")[0]["reason_code"] == "TOOL_NOT_EXPOSED"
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
                    ("update_hypothesis", {"hypotheses": [{"ref": refs["h"], "mechanism": "Wrong author."}]})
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
            refs["h"] = feedback[0]["hypotheses"][0]["ref"]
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
    edits = [next(a for a in actions(store, "update_hypothesis") if a["actor"] == actor)
             for actor in actors.values()]
    assert {a["actor"] for a in edits} == set(actors.values())
    assert all(a["feedback"]["status"] == "FAILED" for a in edits), edits
    assert actions(store, "request")[0]["outcome"] == "REJECTED"
    with store.transaction(write=False) as tx:
        for task in actors:
            graph = load_task_graph(tx, CASE, actors[task])
            assert graph and set(graph.communication_ids()) == {"H1"}
            assert not graph.claims
        assert not tx.relations(CASE)


@pytest.mark.parametrize("add_early", [False, True])
async def test_scoping_expansion_requires_explicit_ledger_update(tmp_path, monkeypatch, add_early):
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
                *([update(item("F"))] if add_early else []),
                ("request", dict(receiver=SCOPING, instruction="Locate endpoint F.")),
                WAIT,
            ]
        if n == 2:
            assert ctx["events"][0]["message"]["primitive"] == "REPORT"
            expected = "BF" if add_early else "B"
            assert rows(store) == [item(d, refs=[], note="") for d in expected]
            assert {row["device"] for row in ctx["projection"]["diagnostic_ledger"]} == set(expected)
            return [update(item("F", "Routing"))]
        f_ledger = next(row for row in ctx["projection"]["diagnostic_ledger"] if row["device"] == "F")
        assert f_ledger["status"] == "PENDING"
        return [WAIT]

    await run_captures(
        store,
        monkeypatch,
        respond,
        {d: {COMMAND: d} for d in "BF"},
        root=SCOPING,
        question="B cannot reach F.",
    )
    assert [e["outcome"] for e in actions(store)] == ["EXECUTED"] * (2 if add_early else 1)
    assert rows(store)[1:] == [item("F", refs=[], note=""), item("F", "Routing", refs=[], note="")]


async def test_shared_nat_candidates_keep_independent_claims(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "nat.db")
    turns, targets, findings = Counter(), [], {}
    interpretations = {
        "Q1": "The active mapping may cover this flow.",
        "Q2": "The mapping may apply only to a different source.",
    }

    def respond(ctx):
        role = ctx["capability"]
        actor = ctx["instance_handle"]
        turns[actor] += 1
        n = turns[actor]
        view = ctx["projection"]
        if role == SCOPING:
            return {1: [topology()], 2: [query()], 3: [handoff("B")]}[n]
        if role == HVA:
            [rid] = ctx["inbound"]
            if n == 1:
                assert "E1" in view["material_refs"]
                return [record(claim(interpretations[rid]))]
            [pin] = view["feedback"][0]["claims"]
            return [
                (
                    "report",
                    dict(
                        request_id=rid,
                        references=[pin],
                        coverage="PARTIAL",
                        verdict="UNDETERMINED",
                        reason="Flow match unknown.",
                    ),
                ),
                WAIT,
            ]
        if n == 1:
            return [read(COMMAND, "B"), update(item("B", "NAT"))]
        if n == 2:
            return [RECORD_SAMPLE]
        if n == 3:
            return [
                hypothesis("A wrong translation pool rewrites the source.", "E1"),
                hypothesis("A reverse mapping diverts replies.", "E1"),
            ]
        if n == 4:
            targets.extend(a["hypotheses"][0]["ref"] for a in view["feedback"])
            return [request(targets[0], "E1"), WAIT]
        if n in (5, 6):
            report = ctx["events"][0]["message"]
            [pin] = report["references"]
            findings[report["request_id"]] = pin
            if n == 5:
                return [request(targets[1], "E1"), WAIT]
            return [update(item("B", "NAT", "UNRESOLVED", refs=[*targets, *findings.values()],
                                note="Return translation remains unknown."))]
        return [WAIT]

    _, _, reads = await run_captures(
        store,
        monkeypatch,
        respond,
        {"B": {COMMAND: "NAT mapping active. Source unknown."}},
        root=SCOPING,
        question="B cannot reach A on the return path.",
    )
    assert reads == [("B", COMMAND)]
    assert len(set(targets)) == len(set(findings.values())) == 2
    targets = [stored_pin(store, ref) for ref in targets]
    findings = {key: stored_pin(store, ref) for key, ref in findings.items()}
    assert rows(store)[1] == item(
        "B", "NAT", "UNRESOLVED", refs=[*targets, *findings.values()],
        note="Return translation remains unknown."
    )
    with store.transaction(write=False) as tx:
        graph = load_task_graph(tx, CASE, tx.execution(CASE)[0])
        assert graph
        claims = [graph.claims[pin.split("@")[0]] for pin in findings.values()]
        assert len({c.producer.instance_handle for c in claims}) == 2
        assert {c.statement for c in claims} == set(interpretations.values())
