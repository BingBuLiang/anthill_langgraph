"""Offline admission through the real SDK tools, journals and immutable capture bindings."""

import json
from collections import Counter

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_evidence_lifecycle import select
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
from test_structural_assertions_k4 import SCOPING, interface, record_nodes, records

from anthill.context.working_set_facts import read_attempts
from anthill.host.grounding import received_content
from anthill.host.history import formal_reports
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.tools import recover_cognition

CONTENT = "EVIDENCE_CONTENT_REQUIRED"
INDEPENDENT = "REPORT_INDEPENDENT_EVIDENCE_REQUIRED"
INSPECT = ("inspect_evidence", {"ref": "E1"})


def relation(source, target="H1@1", kind="SUPPORTS"):
    return dict(source=source, target=target, relation=kind, reason="Link state.")


def report(rid="Q1", verdict="SUPPORTED", coverage="FULL_MECHANISM", refs=("C1@1",)):
    return "report", dict(request_id=rid, coverage=coverage, verdict=verdict,
                          references=list(refs), reason="Verify the assigned link.")


def pressure(*roles):
    def count(messages, tools):
        ctx = json.loads(messages[-1]["content"])
        if ctx.get("capability") in roles and ctx["projection"].get("observation_bodies"):
            return 8192
        return 100

    return {"provider_input_token_count": count}


@pytest.mark.parametrize("basis", ["explicit", "neutral", "direction", "unread", "unread-neutral"])
async def test_three_agents_admission_before_publication(tmp_path, monkeypatch, basis):
    store = SQLiteDomainStore(tmp_path / "three.db")
    turns = Counter()
    scope = iter([
        [read("ip addr")], [RECORD_SAMPLE], [record_nodes(["E1"], interface("N"))],
        [("handoff", {"receiver": GDA, "references": ["N"]})],
    ])
    unread = basis.startswith("unread")
    roles = [GDA, HVA] if unread else [GDA]

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        feedback = ctx["projection"]["feedback"]
        if role == SCOPING:
            return next(scope)
        if role == GDA:
            if n == 1:
                return [("update_hypothesis", hypotheses(1)[1])]
            if n == 2:
                return [("request", dict(receiver=HVA, hypothesis="H1", references=["E1"])), WAIT]
            if unread:
                return [WAIT]
            if n == 3:
                mid = ctx["events"][0]["message"]["message_id"]
                _, args = proposal("H1@1", [mid])
                location = args["locations"][0] | {"sources": ["C1@1"]}
                valid = args | {"locations": [location], "sources": ["C1@1"]}
                return [
                    ("save_diagnosis", valid | {"sources": ["E1", "C1@1"]}),
                    ("save_diagnosis", args | {"sources": ["C1@1"]}),
                    ("save_diagnosis", valid),
                ]
            assert n == 4 and [r.get("reason_code") for r in feedback] == [CONTENT, CONTENT, None]
            assert feedback[2]["result"] == "R1"
            return [("finish_diagnosis", {"results": ["R1"]})]
        if n == 1:
            if basis == "explicit":
                claim = {"statement": "Link down.", "sources": ["E1"],
                         "relations": [{"target": "H1@1", "relation": "SUPPORTS",
                                        "reason": "Link state."}]}
                return [("update_claim", {"claims": [claim], "relations": [
                    relation("E1"), relation("E999"),
                ]})]
            claim = {"statement": "Link down.", "sources": ["E1"]}
            if basis in ("direction", "unread"):
                claim["relations"] = [{"target": "H1@1", "relation": "SUPPORTS",
                                       "reason": "Link state."}]
            batch = {"claims": [claim]}
            if basis == "unread":
                batch["relations"] = [relation("E1")]
                return [("update_claim", batch),
                        ("update_claim", {"relations": [relation("E1")]})]
            return [("update_claim", batch)]
        if basis == "explicit":
            if n == 2:
                assert feedback[0]["status"] == "FAILED", feedback
                assert any(e["path"] == "relations[1].source" for e in feedback[0]["errors"])
                with store.transaction(write=False) as tx:
                    graph = recover_cognition(tx, CASE)["T0"]
                    assert not graph.claims and not graph.relations
                    assert not [e for e in tx.cognition_events(CASE, "T0")
                                if e["kind"] == "cognition_committed"
                                and e["payload"]["producer"]["role"] == HVA]
                return [("update_claim", {"claims": [{
                    "statement": "Link down.", "sources": ["E1"],
                    "relations": [{"target": "H1@1", "relation": "SUPPORTS",
                                   "reason": "Link state."}],
                }]})]
            if n == 3:
                assert feedback[0]["status"] == "RECORDED", feedback
                assert feedback[0]["claims"] == ["C1@1"]
                return [("update_claim", {"relations": [relation("E1", "C1@1")]})]
            assert n == 4 and feedback[0]["status"] == "RECORDED", feedback
            return [report(), WAIT]
        if unread:
            assert ctx["inbound"] == ["Q1"]
            assert feedback[0]["status"] == "FAILED"
            [issue] = feedback[0]["errors"]
            assert issue["path"] == "claims[0].sources[0]"
            assert "inspect_evidence" in issue["message"] and "E1" in issue["message"]
            if basis == "unread":
                assert feedback[1]["status"] == "FAILED"
                [edge_issue] = feedback[1]["errors"]
                assert edge_issue["path"] == "relations[0].source"
                assert "inspect_evidence" in edge_issue["message"] and "E1" in edge_issue["message"]
            return [report(verdict="UNDETERMINED", refs=()), WAIT]
        assert feedback[0]["status"] == "RECORDED", feedback
        assert feedback[0]["claims"] == ["C1@1"]
        return [report(), WAIT]

    result, _, reads = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "x" * 52 + "\n"}},
        root=SCOPING, provider_options=pressure(*roles),
    )
    assert len(reads) == 1 and turns[HVA] == (4 if basis == "explicit" else 2)
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        assert not any(a.actual for a in read_attempts(tx, CASE, "A2"))
        assert received_content(tx, CASE, "A3")("E1") == (not unread)
        [review] = list(formal_reports(tx, CASE))
        if unread:
            graph = recover_cognition(tx, CASE)["T0"]
            assert not graph.claims and not graph.relations
            assert not [e for e in tx.cognition_events(CASE, "T0")
                        if e["kind"] == "cognition_committed"
                        and e["payload"]["producer"]["role"] == HVA]
            assert review["verdict"] == "UNDETERMINED"
            assert not tx.saved_result(CASE, "R1")
        else:
            assert result.status == "COMPLETED" and result.diagnosis_result
            assert result.diagnosis_result.evidence_ids == ("E1",)
            assert review["verdict"] == "SUPPORTED"
            graph = recover_cognition(tx, CASE)["T0"]
            [ground] = [r for r in graph.active_relations
                        if r.source.ref == "E1" and r.relation == "GROUNDS"]
            claim_links = [r for r in graph.active_relations
                           if r.source == ground.target and r.relation == "SUPPORTS"]
            assert len(claim_links) == (0 if basis == "neutral" else 1)
            if claim_links:
                assert claim_links[0].target.ref in graph.hypothesis_refs
                assert claim_links[0].target.version == 1
            if basis == "explicit":
                graph = recover_cognition(tx, CASE)["T0"]
                [evidence_edge] = [r for r in graph.active_relations
                                   if r.source.ref == "E1" and r.relation == "SUPPORTS"]
                [claim_edge] = [r for r in graph.active_relations
                                if r.source == evidence_edge.target and r.relation == "SUPPORTS"]
                assert evidence_edge.target.version == claim_edge.source.version == 1
                assert claim_edge.target.ref in graph.hypothesis_refs
                assert claim_edge.target.version == 1


@pytest.mark.parametrize("verdict", ["SUPPORTED", "REFUTED"])
@pytest.mark.parametrize("coverage", ["FULL_MECHANISM", "PARTIAL"])
async def test_reviewer_must_personally_receive_one_frozen_span(
    tmp_path, monkeypatch, verdict, coverage,
):
    store = SQLiteDomainStore(tmp_path / "review.db")
    turns = Counter()
    answer = report("Q2", verdict, coverage)

    def respond(ctx):
        actor = ctx["instance_handle"]
        turns[actor] += 1
        n = turns[actor]
        feedback = ctx["projection"]["feedback"]
        if actor == "A1":
            if n == 1:
                append_observation(store, data=b"first\nsecond\n")
                append_observation(store, data=b"unrelated\n")
                return [("update_hypothesis", hypotheses(2)[1])]
            if n <= 3:
                return [request(f"H{n - 1}", "Check separately."), WAIT]
            return [WAIT]
        if actor == "A2":
            if n == 1:
                return [select([1, 1], [2, 2])]
            if n == 2:
                return [("update_claim", {
                    "claims": [dict(statement="Observed link.", sources=["E1", "E2"])],
                })]
            assert n == 3 and feedback[0]["status"] == "RECORDED"
            assert feedback[0]["claims"] == ["C1@1"]
            return [report(coverage="PARTIAL"), WAIT]
        assert actor == "A3" and ctx["inbound"] == ["Q2"]
        if n == 1:
            return [answer]
        if n == 2:
            assert feedback[0]["reason_code"] == INDEPENDENT
            assert "E1, E2" in str(feedback[0])
            return [("read_observation", {"purpose": "Verify output.", "observation": "O2"})]
        if n == 3:
            assert feedback[0]["result"]["text"] == "unrelated\n"
            return [INSPECT, answer]
        if n == 4:
            assert feedback[0]["result"]["text"] == "first\n"
            assert feedback[1]["reason_code"] == INDEPENDENT
            return [answer, WAIT]
        raise AssertionError(feedback)

    await diagnose(store, monkeypatch, respond)
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        first, second = formal_reports(tx, CASE)
        assert first["sender"] != second["sender"]
        assert (second["verdict"], second["coverage"]) == (verdict, coverage)
        received = received_content(tx, CASE, "A3")
        assert received("E1") and not received("E2")
        assert not tx.relations(CASE)


@pytest.mark.parametrize("kind", ["SUPPORTS", "REFUTES"])
async def test_bound_directions_are_atomic_and_require_each_source(tmp_path, monkeypatch, kind):
    store = SQLiteDomainStore(tmp_path / "claims.db")
    turns = Counter()
    link = {"target": "H1@1", "relation": kind, "reason": "Link state."}
    original = {"statement": "Link.", "sources": ["E1"]}

    def write(*edges, claims=()):
        return "update_claim", {"claims": list(claims), "relations": list(edges)}

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        feedback = ctx["projection"]["feedback"]
        if role == GDA:
            if n == 1:
                append_observation(store, data=b"link\nother\n")
                return [("update_hypothesis", hypotheses(2)[1]), select([1, 1], [2, 2])]
            if n == 2:
                return [("update_hypothesis", {"hypotheses": [{"ref": "H2@1", "sources": ["E1", "E2"]}]})]
            if n == 3:
                return [request("H1", "Check link."), WAIT]
            return [WAIT]
        if n == 1:
            return [write(claims=[original]), write(claims=[original | {"relations": [link]}]),
                    INSPECT, write(relation("E1", kind=kind))]
        if n == 2:
            assert [r.get("status") for r in feedback] == ["FAILED", "FAILED", None, "FAILED"]
            assert "claims[0].sources[0]" in str(feedback[0])
            assert "inspect_evidence" in str(feedback[0])
            assert ctx["inbound"] == ["Q1"]
            return [write(claims=[original | {"name": "a"}]),
                    write(claims=[dict(statement="Chain.", sources=["local:a"])]),
                    write(claims=[original | {"relations": [link]}])]
        if n == 3:
            assert [r["status"] for r in feedback] == ["FAILED", "FAILED", "RECORDED"], json.dumps(feedback)
            assert feedback[0]["errors"][0]["path"] == "claims[0].name"
            assert feedback[1]["errors"][0]["path"] == "claims[0].sources[0]"
            assert "exact reference" in feedback[1]["errors"][0]["message"]
            assert feedback[2]["claims"] == ["C1@1"]
            return [
                write(relation("E1", kind=kind), relation("E2", kind=kind),
                      claims=[dict(statement="Must not survive.", sources=["E1"])]),
                write(claims=[dict(statement="Changed.", ref="C1@1", sources=["E2"],
                                   relations=[link])]),
                write(relation("E2", "C1@1", kind)),
                write(relation("E2", kind=kind)),
            ]
        if n == 4:
            assert [r["status"] for r in feedback] == ["FAILED"] * 4, json.dumps(feedback)
            for i, path in enumerate(("relations[1].source", "claims[0].sources[0]",
                                      "relations[0].source", "relations[0].source")):
                assert any(e["path"] == path and "inspect_evidence" in e["message"]
                           for e in feedback[i]["errors"]), json.dumps(feedback[i])
            with store.transaction(write=False) as tx:
                graph = recover_cognition(tx, CASE)["T0"]
                assert len(graph.claims) == 1
                assert [c.version for c in graph.claims.values()] == [1]
                assert not any(r.source.ref == "E2" and r.target.ref != graph.hypothesis_refs[1]
                               for r in graph.relations)
            return [write(relation("E1", "C1@1", kind), relation("E1", kind=kind)),
                    report(refs=["E1"])]
        assert n == 5 and feedback[0]["status"] == "RECORDED", json.dumps(feedback)
        assert feedback[1]["reason_code"] == "REPORT_EVIDENCE_DENIED"
        return [report(verdict="PROVISIONAL"), WAIT]

    await diagnose(store, monkeypatch, respond)
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        graph = recover_cognition(tx, CASE)["T0"]
        assert [c.version for c in graph.claims.values()] == [1]
        assert len(graph.relations) == 6
        [review] = formal_reports(tx, CASE)
        assert review["verdict"] == "PROVISIONAL"
        assert len([r for r in tx.cognition_events(CASE, "T0")
                    if r["kind"] == "cognition_committed"
                    and r["payload"]["producer"]["role"] == HVA]) == 2


async def test_unread_topology_and_ordinary_references(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "topology.db")
    turns = Counter()
    edit = ("correct_topology", dict(sources=["E1"], basis="observed", replace_properties=[
        dict(node_id="N", property="port", value="up"),
    ]))

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        feedback = ctx["projection"]["feedback"]
        if role == SCOPING:
            if n == 1:
                append_observation(store)
                return [RECORD_SAMPLE]
            if n == 2:
                return [record_nodes(["E1"], interface("N", properties={"port": "?"}),
                                     basis="unresolved")]
            if n == 3:
                assert feedback[0]["result"]["status"] == "UPDATED"
                return [record_nodes(["E1"], interface("A")),
                        record_nodes(["E1"], interface("B"), basis="inferred"), edit]
            if n == 4:
                assert [r.get("reason_code") for r in feedback] == [CONTENT] * 3
                return [("correct_topology", dict(retract_nodes=["N"], reason="Wrong node.",
                                                 sources=["E1"], basis="observed"))]
            assert n == 5 and feedback[0]["result"]["status"] == "UPDATED"
            return [("handoff", {"receiver": GDA, "references": ["E1"]})]
        if role == GDA:
            if n == 1:
                return [("record_hypotheses", {"hypotheses": [
                    {"mechanism": "Check link.", "sources": ["E1"]},
                ]}), ("save_diagnosis", dict(kind="PARTIAL", summary="Link.",
                                             sources=["E1"], unresolved=["Peer."]))]
            if n == 2:
                assert feedback[1]["reason_code"] == CONTENT
                return [("revise_hypothesis", dict(ref="H1@1", mechanism="Link.", sources=["E1"]))]
            if n == 3:
                assert feedback[0]["outcome"] == "EXECUTED"
                return [("request", dict(receiver=HVA, hypothesis="H1", references=["E1"])), WAIT]
            return [WAIT]
        if n == 1:
            return [("inform", dict(receiver=GDA, references=["E1"])), WAIT]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, root=SCOPING,
                   provider_options=pressure(SCOPING, GDA, HVA))
    for name in ("request", "handoff", "inform"):
        assert records(store, name)[0]["outcome"] == "ACCEPTED"
    with store.transaction(write=False) as tx:
        assert not tx.saved_result(CASE, "R1")
        assert not any(received_content(tx, CASE, a)("E1") for a in tx.instances(CASE))
        assert tx.topology(CASE).nodes["N"].retracted
        assert set(tx.topology(CASE).nodes) == {"N"}


def window(start, end, oid="O1", stream="stdout"):
    return [oid, stream, start, end, f"window:{oid}:{start}:{end}"]


def input_turn(tx, case, actor, turn, resident, *, failed=None, valid=True, historical=()):
    """Controlled provider journal for retry/cutoff cases unavailable on a normal wire."""
    from anthill.host.history import record_reply

    tx.claim_turn(case, actor, turn)
    tx.record(case, kind="invoked", actor=actor, turn=turn)
    for number, rows in enumerate([resident] if failed is None else [failed, resident], 1):
        attempt = dict(actor=actor, turn=turn, attempt=number, wire_sha256=f"{turn}-{number}")
        tx.record(case, kind="provider_request", payload=dict(
            attempt, presentation=dict(resident=rows, historical=historical),
        ))
        if number == 1 and failed is not None:
            tx.record(case, kind="provider_failure", payload=attempt)
            tx.record(case, kind="retry", actor=actor, turn=turn, attempt=2)
        else:
            tx.record(case, kind="provider_response", payload=attempt)
    pins = [row[-1] for row in resident]
    tx.record(case, kind="material_delivered", actor=actor, turn=turn, refs=pins, raw_spans=pins)
    if valid:
        record_reply(tx, case, actor, turn, {"tool_calls": []})
    else:
        tx.record(case, kind="model_failure", actor=actor, turn=turn)
    tx.end_turn(case, turn)


PARTIAL = dict(kind="PARTIAL", summary="Link.", basis=["E1"], unresolved=["Peer."])


@pytest.mark.parametrize(("inputs", "allowed"), [
    ([dict(resident=[window(0, 4), window(4, 10)])], True),
    ([dict(resident=[window(0, 5), window(4, 10)])], True),
    ([dict(resident=[window(0, 4), window(5, 10)])], False),
    ([dict(resident=[window(0, 4)]), dict(resident=[window(4, 10)])], False),
    ([dict(resident=[window(0, 10, "O2")])], False),
    ([dict(resident=[window(0, 10, stream="stderr")])], False),
    ([dict(failed=[window(0, 10)], resident=[])], False),
    ([dict(failed=[], resident=[window(0, 10)])], True),
    ([dict(resident=[window(0, 10)], valid=False)], False),
    ([dict(resident=[], historical=[["page", 0, "E1", 0, 10]])], False),
])
def test_exact_coverage_after_reopen(tmp_path, inputs, allowed):
    from anthill.contracts.references import ReferenceIssue
    from anthill.evidence.pool import register_span
    from anthill.host.results import admit_finish, propose_result
    from tests.archive_fixture import archive_case

    store = SQLiteDomainStore(tmp_path / "windows.db")
    record, _, _, actor, _ = archive_case(store, CASE)
    data = b"0123456789"
    source = record(data=data, stderr=data)
    record("O2", data=data)
    with store.transaction() as tx:
        register_span(tx, CASE, "O1", source.raw_output_refs[0], 0, data)
        if inputs[0].get("historical"):
            tx.record(CASE, kind="material_delivered", actor=actor, turn="page",
                      refs=["E1"], raw_spans=["E1"])
            tx.record(CASE, kind="action", actor=actor, turn="page", ordinal=0,
                      name="inspect_evidence", outcome="EXECUTED",
                      result=dict(status="HISTORICAL_ONLY", evidence_id="E1",
                                  current_citation=False, byte_range=[0, 10]))
        for i, row in enumerate(inputs):
            input_turn(tx, CASE, actor, f"T{i + 9}", **row)
        assert received_content(tx, CASE, actor)("E1") == allowed
    with SQLiteDomainStore(store.path).transaction() as tx:
        attempts = read_attempts(tx, CASE, actor)
        assert len(attempts) == len(inputs)
        if inputs[0].get("historical"):
            assert attempts[0].actual and attempts[0].references[0][0].startswith("historical:")
        if allowed:
            saved = propose_result(tx, CASE, actor, PARTIAL)
            assert admit_finish(tx, CASE, actor, [saved]).evidence_ids == ("E1",)
        else:
            with pytest.raises(ReferenceIssue, match=CONTENT):
                propose_result(tx, CASE, actor, PARTIAL)
            assert not tx.saved_result(CASE, "R1")


def test_save_cutoff_and_later_receipts(tmp_path):
    from anthill.contracts.references import ReferenceIssue
    from anthill.evidence.pool import register_span
    from anthill.host.results import admit_finish, propose_result
    from tests.archive_fixture import archive_case

    store = SQLiteDomainStore(tmp_path / "cutoff.db")
    record, _, _, actor, _ = archive_case(store, CASE)
    source = record(data=b"link")
    with store.transaction() as tx:
        register_span(tx, CASE, "O1", source.raw_output_refs[0], 0, b"link")
        input_turn(tx, CASE, actor, "T9", [])
        with pytest.raises(ReferenceIssue, match=CONTENT):
            propose_result(tx, CASE, actor, PARTIAL)
        # A storage-only counterexample must fail admission before fingerprint comparison.
        invalid = tx.save_result(CASE, actor, PARTIAL, "unadmitted")
        input_turn(tx, CASE, actor, "T10", [window(0, 4)])
        with pytest.raises(ReferenceIssue, match=CONTENT):
            admit_finish(tx, CASE, actor, [invalid])
        good = propose_result(tx, CASE, actor, PARTIAL)
        assert good != invalid and admit_finish(tx, CASE, actor, [good]).evidence_ids == ("E1",)


def test_q37_truncated_window_checks_all_spans_once(tmp_path, monkeypatch):
    from anthill.context import working_set_facts
    from anthill.contracts.references import ReferenceIssue
    from anthill.evidence.pool import register_span
    from anthill.host.history import delivery_receipt
    from anthill.host.results import propose_result
    from tests.archive_fixture import archive_case

    store = SQLiteDomainStore(tmp_path / "q37.db")
    record, _, _, actor, _ = archive_case(store, CASE)
    data = b"x" * 13689
    raw = record("O14", data=data).raw_output_refs[0]
    calls = []
    original = working_set_facts.read_attempts

    def counted(*args):
        calls.append(args[2])
        return original(*args)

    monkeypatch.setattr(working_set_facts, "read_attempts", counted)
    with store.transaction() as tx:
        input_turn(tx, CASE, actor, "T16", [window(0, 8192, "O14")])
        for i in range(5):
            register_span(tx, CASE, "O14", raw, i, data[i:i + 1])
        for start, end in [(0, 2332), (2332, 4700), (4700, 7313), (7313, 8196)]:
            register_span(tx, CASE, "O14", raw, start, data[start:end])
        refs = ["E6", "E7", "E8", "E9"]
        assert propose_result(tx, CASE, actor, PARTIAL | {"basis": refs[:3]}) == "R1"
        assert calls == [actor]
        with pytest.raises(ReferenceIssue, match="E9"):
            propose_result(tx, CASE, actor, PARTIAL | {"basis": refs})
        assert calls == [actor, actor]
        assert not any(delivery_receipt(tx, CASE, actor, ref) for ref in refs)


@pytest.mark.parametrize("change", ["append", "revise", "retract"])
async def test_reuse_claim_after_source_or_relation_change(tmp_path, monkeypatch, change):
    store = SQLiteDomainStore(tmp_path / "scope.db")
    turns = Counter()
    reviews = {}
    partial = dict(kind="PARTIAL", summary="Link.", unresolved=["Peer."])

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        feedback = ctx["projection"]["feedback"]
        if role == GDA:
            if n == 1:
                append_observation(store, data=b"link\npeer\n")
                return [("update_hypothesis", hypotheses(1)[1])]
            if n == 2:
                return [request("H1", "Check link."), WAIT]
            if n == 3:
                reviews["H1@1"] = [ctx["events"][0]["message"]["message_id"]]
                return [("save_diagnosis", partial | {"sources": ["C1@1"]}),
                        ("retract_relation", {"relation_ref": "rel:2", "reason": "Not mine."}),
                        request("H1", "Recheck the exact source."), WAIT]
            if n == 4:
                assert feedback[0]["result"] == "R1"
                assert feedback[1]["status"] == "FAILED", json.dumps(feedback)
                assert "originating" in str(feedback[1])
                pin = "C1@2" if change == "revise" else "C1@1"
                action: dict[str, object] = {**partial, "sources": [pin]}
                if change == "append":
                    action["reports"] = reviews
                return [("save_diagnosis", action)]
            if n == 5:
                saved = "R1" if change == "retract" else "R2"
                assert feedback[0]["result"] == saved
                return [("finish_diagnosis", {"results": [saved]})]
            return [WAIT]
        if n == 1:
            return [select([1, 1], [2, 2])]
        if n == 2:
            return [("update_claim", {"claims": [dict(
                statement="Link.", sources=["E1"],
                relations=[dict(target="H1@1", relation="SUPPORTS", reason="Observed.")],
            )]})]
        if n == 3:
            return [report(), WAIT]
        if n == 4:
            if change == "append":
                return [("update_claim", {"claims": [
                    dict(ref="C1@1", sources=["E1", "E2"]),
                ]})]
            if change == "revise":
                return [("update_claim", {"claims": [
                    dict(ref="C1@1", statement="Revised.", sources=["E1"]),
                ]})]
            return [("retract_relation", dict(relation_ref="rel:2", reason="Wrong link."))]
        assert n == 5 and feedback[0]["status"] in ("RECORDED", "RETRACTED"), json.dumps(feedback)
        if change == "append":
            assert feedback[0]["claims"] == ["C1@1"] and feedback[0]["relations_added"] == 1
        return [report("Q2", "UNDETERMINED", refs=()), WAIT]

    result, _ = await diagnose(store, monkeypatch, respond, provider_options=pressure(GDA))
    assert turns[GDA] >= 5 and len(records(store, "save_diagnosis")) == 2
    with store.transaction(write=False) as tx:
        assert bool(tx.saved_result(CASE, "R2")) == (change != "retract")
        first = next(iter(formal_reports(tx, CASE)))
        assert [b["evidence"] for b in first["claim_basis"].values()] == [["E1"]]
        assert result.status == "COMPLETED"
        assert not any(a.actual for a in read_attempts(tx, CASE, "A1"))


@pytest.mark.parametrize("change", ["revoked", "expired", "version", "corrupt"])
def test_old_receipt_never_reauthorizes_a_source(tmp_path, monkeypatch, change):
    from anthill.contracts.errors import ContractViolation
    from anthill.evidence import anchors, sources
    from anthill.evidence.pool import register_span
    from anthill.host.results import propose_result
    from tests.archive_fixture import archive_case

    store = SQLiteDomainStore(tmp_path / "invalid.db")
    record, _, _, actor, _ = archive_case(store, CASE)
    raw = record(data=b"link").raw_output_refs[0]
    with store.transaction() as tx:
        register_span(tx, CASE, "O1", raw, 0, b"link")
        input_turn(tx, CASE, actor, "T1", [window(0, 4)])
        assert received_content(tx, CASE, actor)("E1")
        if change == "revoked":
            monkeypatch.setattr(sources, "authorized_stdout", lambda *_: False)
        elif change == "expired":
            monkeypatch.setattr(anchors, "observation_fresh", lambda *_: False)
        elif change == "version":
            tx.record(CASE, kind="runtime_epochs", config_epoch="old", state_epoch="old")
        else:
            blob, = tmp_path.rglob(raw.digest)
            blob.write_bytes(b"XXXX")
        code = {"revoked": "EVIDENCE_SOURCE_UNAVAILABLE", "expired": "EVIDENCE_OBSERVATION_EXPIRED",
                "version": "EVIDENCE_VERSION_MISMATCH", "corrupt": "RAW_OUTPUT_DIGEST_MISMATCH"}
        with pytest.raises(ContractViolation, match=code[change]):
            propose_result(tx, CASE, actor, PARTIAL)
        assert not tx.saved_result(CASE, "R1")


async def test_shared_reference_guidance_on_sdk_wire(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "feedback.db")
    wires = []
    partial = dict(kind="PARTIAL", summary="Link.", unresolved=["Peer."])

    def respond(ctx):
        if len(wires) == 1:
            append_observation(store)
            return [hypotheses(1), RECORD_SAMPLE]
        if len(wires) == 2:
            return [
                ("request", dict(receiver=HVA, hypothesis="H1@1", references=["O1"])),
                ("save_diagnosis", partial),
                ("save_diagnosis", partial | {"sources": ["E987"]}),
            ]
        if len(wires) == 3:
            return [("save_diagnosis", dict(kind="ABSTAIN", reason="No evidence."))]
        return [("finish_diagnosis", {"results": ["R1"]})]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    tools = {t["function"]["name"]: t["function"] for t in wires[1]["tools"]}
    assert "without reading" in tools["record_evidence"]["description"]
    assert "authorized Evidence IDs" in tools["request"]["parameters"]["properties"][
        "references"]["description"]
    request_error, missing, invalid = [json.loads(m["content"]) for m in wires[2]["messages"]
                                       if m["role"] == "tool"][-3:]
    assert request_error["detail"][0]["field_path"] == "references[0]"
    assert "authorized Evidence IDs" in request_error["detail"][0]["message"]
    assert "you have read" in missing["detail"][0]["message"]
    assert invalid["reason_code"] == "DIAGNOSIS_BASIS_NOT_DELIVERED"
    issue = invalid["detail"][0]
    assert issue["field_path"] == "sources[0]" and issue["referenceable"] is False
    assert "unavailable" in issue["message"] and "Correct the source" in issue["next_step"]
    assert invalid["result"]["errors"][0]["guidance"] == issue["next_step"]
