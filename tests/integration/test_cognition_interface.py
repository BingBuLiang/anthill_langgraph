"""Exercise the public E–C–H tools over the actual SDK, Case and SQLite boundaries."""

import json
from collections import Counter

import pytest
from test_runtime_evaluation import (
    CASE, FACT, GDA, HVA, INSPECT, WAIT, append_observation, diagnose, proposal,
)
from test_structural_assertions_k4 import CFG, STATE, StructuralEnvironment, archive_raw

from anthill.case.records import CaseStatus
from anthill.host.cognition import recover_cognition
from anthill.host.report_authority import formal_reports
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def rejected(action, field, code=None):
    assert action["outcome"] == "REJECTED", action
    result = action["result"]
    assert result["status"] == "REJECTED" and result["committed"] is False
    issue = next(e for e in result["errors"] if e["field"] == field)
    assert issue["guidance"] and issue["code"]
    if code:
        assert issue["code"] == code
    return issue


@pytest.mark.parametrize(("name", "args", "field"), [
    ("record_claims", {"claims": [
        {"name": "shared", "statement": "A local observation."},
        {"name": "shared", "statement": "A different observation."},
    ]}, "claims[1].name"),
    ("record_claims", {"claims": [{
        "statement": "The local service is closed.",
        "refutes": [{"target": "hyp:missing@1", "reason": "An open service was required."}],
    }]}, "claims[0].refutes[0].target"),
    ("record_claims", {"claims": [{
        "statement": "The record indicates a lock.", "supports": [{"target": "hyp:missing@1"}],
    }]}, "claims[0].supports[0].reason"),
    ("record_hypotheses", {"hypotheses": [{
        "mechanism": "A local lock.", "fault_targets": ["EXAMPLE", "ABSENT"],
    }]}, "hypotheses[0].fault_targets[1]"),
])
async def test_rejected_batch_reports_original_field(tmp_path, monkeypatch, name, args, field):
    store = SQLiteDomainStore(tmp_path / "feedback.db")
    wires = []

    def respond(ctx):
        if len(wires) == 1:
            return [(name, args)]
        if len(wires) == 2:
            [reply] = ctx["workbench"]["feedback"]
            issue = rejected(reply, field)
            if "reason" in field:
                assert issue["code"] == "RELATION_REASON_REQUIRED"
            if "fault_targets" in field:
                assert "EXAMPLE" in json.dumps(issue)
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    assert len(wires) >= 2
    with store.transaction(write=False) as tx:
        assert not any(e["kind"] == "cognition_committed" for e in tx.diagnosis_events(CASE))


async def test_inline_relation_uses_edited_claim_but_explicit_old_pin_is_not_upgraded(
    tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "edits.db")
    wires, refs = [], {}

    def link(source):
        return "record_claims", {"relations": [
            {"source": source, "target": refs["target"], "relation": "GROUNDS"},
        ]}

    def respond(ctx):
        n = len(wires)
        rows = ctx["workbench"]["feedback"]
        if n == 1:
            append_observation(store)
            return [INSPECT, ("record_hypotheses", {"hypotheses": [{"mechanism": "The service is open."}]})]
        if n == 2:
            [refs["target"]] = rows[1]["result"]["hypotheses"]
            return [("record_claims", {"claims": [
                {"statement": "The service has a status record.", "sources": [FACT]},
            ]})]
        if n == 3:
            [refs["old"]] = rows[0]["result"]["claims"]
            return [("record_claims", {"claims": [{
                "revise": refs["old"], "statement": "The service was closed.", "sources": [FACT],
                "refutes": [{"target": refs["target"], "reason": "The recorded state is closed."}],
            }]})]
        if n == 4:
            assert rows[0]["outcome"] == "EXECUTED", rows
            [refs["new"]] = rows[0]["result"]["claims"]
            assert refs["new"] == refs["old"].split("@")[0] + "@2"
            return [link(refs["old"])]
        if n == 5:
            rejected(rows[0], "relations[0].source")
            return [link(refs["new"])]
        if n == 6:
            assert rows[0]["result"]["relations_added"] == 1
            return [link(refs["new"])]
        if n in (7, 8):
            assert rows[0]["result"]["status"] == "UNCHANGED"
            assert rows[0]["result"]["relations_added"] == 0
            if n == 7:
                return [link(refs["new"])]
            repeated = ctx["repetition_feedback"]
            assert repeated["tool"] == "record_claims" and repeated["count"] == 2
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    assert len(wires) >= 8
    with store.transaction(write=False) as tx:
        state = recover_cognition(tx, CASE)
        old = refs["old"].split("@")[0]
        assert state.claim_at(old, 1).statement == "The service has a status record."
        assert state.claim_at(old, 2).statement == "The service was closed."
        links = [edge for edge in state.relations if edge.source.ref == old]
        assert sorted((edge.relation, edge.source.version) for edge in links) == [
            ("GROUNDS", 2), ("REFUTES", 2),
        ]


async def test_correction_counterevidence_and_independent_recheck_of_revised_mechanism(
    tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "independent.db")
    turns = Counter()
    menus, reports, refs = [], [], {}
    finding = "The operation timed out."
    revised = "The service was closed, so the destination could not be reached."
    support = "The closed service prevented completion."
    refutation = "This alternative requires an open service, but the service was closed."

    def request(*targets):
        return [("request", {"receiver": HVA, "content": "Independently review the mechanism.",
                             "targets": targets, "references": [refs["finding"]]}), WAIT]

    def report(ctx, *judgments):
        return [("report", {"request_id": ctx["inbound"][0], "reviews": [
            {"target_ref": target, "coverage": "FULL_MECHANISM", "verdict": verdict,
             "reason": reason, "references": [refs["independent"]]}
            for target, verdict, reason in judgments
        ]}), WAIT]

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        rows = ctx["workbench"]["feedback"]
        menu = menus[-1]
        assert not {"submit_claims", "propose_hypotheses"} & menu
        assert "record_claims" in menu

        if role == HVA:
            assert not {"record_hypotheses", "revise_hypothesis"} & menu
            if n == 1:
                assert ctx["events"][0]["message"]["targets"] == [refs["first"], refs["other"]]
                return [INSPECT]
            if n == 2:
                assert rows[0]["outcome"] == "EXECUTED"
                return [("record_claims", {"claims": [
                    {"revise": refs["finding"], "statement": "Overwrite another producer."},
                ]})]
            if n == 3:
                rejected(rows[0], "claims[0].revise")
                return [("record_claims", {"claims": [{
                    "statement": "The service was closed.", "sources": [FACT],
                    "supports": [{"target": refs["first"], "reason": support}],
                    "refutes": [{"target": refs["other"], "reason": refutation}],
                }]})]
            if n == 4:
                result = rows[0]["result"]
                assert result["status"] == "RECORDED" and result["relations_added"] == 3
                [refs["independent"]] = result["claims"]
                return report(ctx, (refs["first"], "SUPPORTED", support),
                              (refs["other"], "REFUTED", refutation))
            assert n == 5 and ctx["events"][0]["message"]["targets"] == [refs["revised"]]
            return report(ctx, (refs["revised"], "SUPPORTED", support))

        assert role == GDA and {"record_hypotheses", "revise_hypothesis"} <= menu
        if n == 1:
            append_observation(store, epochs={"config_epoch": CFG, "state_epoch": STATE})
            source = archive_raw(store, text="Operation timed out.\n")
            return [("read_observation", {"observation": source})]
        if n == 2:
            refs["span"] = rows[0]["result"]["material_ref"]
            assert refs["span"].startswith("span:")
            return [("record_claims", {"claims": [
                {"statement": "Should roll back.", "sources": [refs["span"]]},
                {"statement": finding, "sources": ["span:not-delivered"]},
            ]})]
        if n == 3:
            rejected(rows[0], "claims[1].sources[0]", "SOURCE_UNAVAILABLE")
            with store.transaction(write=False) as tx:
                assert not any(e["kind"] == "cognition_committed" for e in tx.diagnosis_events(CASE))
            return [("record_claims", {"claims": [{"statement": finding, "sources": [refs["span"]]}]})]
        if n == 4:
            result = rows[0]["result"]
            assert result["status"] == "RECORDED" and result["relations_added"] == 1
            [refs["finding"]] = result["claims"]
            return [("record_hypotheses", {"hypotheses": [
                {"mechanism": mechanism, "fault_targets": ["EXAMPLE"], "sources": [refs["finding"]]}
                for mechanism in ("The service is closed.", "The open service is overloaded.")
            ]}), INSPECT]
        if n == 5:
            assert rows[0]["result"]["status"] == "RECORDED"
            refs["first"], refs["other"] = rows[0]["result"]["hypotheses"]
            return request(refs["first"], refs["other"])
        if n in (6, 10):
            [msg] = [e["message"] for e in ctx["events"] if "reviews" in e.get("message", {})]
            reports.append(msg["message_id"])
            if n == 6:
                return [("revise_hypothesis", {"ref": refs["first"], "mechanism": revised,
                                               "sources": [refs["finding"]]})]
            return [proposal(refs["revised"], [reports[-1]])]
        if n == 7:
            result = rows[0]["result"]
            assert result["status"] == "RECORDED"
            [refs["revised"]] = result["hypotheses"]
            assert refs["revised"] == refs["first"].split("@")[0] + "@2"
            return [("revise_hypothesis", {"ref": refs["first"], "mechanism": "Stale edit."})]
        if n == 8:
            issue = rejected(rows[0], "ref", "STALE_VERSION")
            assert refs["revised"] in json.dumps(issue)
            return [proposal(refs["revised"], reports)]
        if n == 9:
            assert rows[0]["outcome"] == "REJECTED", rows
            return request(refs["revised"])
        assert n == 11 and rows[0]["outcome"] == "EXECUTED", rows
        return [("finish", {"content": revised, "references": [rows[0]["result"]]})]

    result, _ = await diagnose(store, monkeypatch, respond, menus=menus,
                               environment=StructuralEnvironment(), allow_model_raw_output=True)
    assert result.status == CaseStatus.COMPLETED
    assert result.diagnosis_result.proposal.report_refs == (reports[-1],)
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        state = recover_cognition(tx, CASE)
        assert len(state.claims) == 2 and len(state.hypothesis_refs) == 2
        first = refs["first"].split("@")[0]
        assert state.hypothesis_at(first, 1).mechanism == "The service is closed."
        assert state.hypothesis(first).mechanism == revised
        claim = state.claims[refs["finding"].split("@")[0]]
        assert claim.statement == finding and claim.producer.role == GDA and claim.version == 1
        [span_edge] = [edge for edge in state.relations if edge.source.ref == refs["span"]]
        assert span_edge.target.ref == claim.ref and span_edge.citation_receipt_ids
        directions = {(edge.relation, edge.target.ref, edge.target.version, edge.reason)
                      for edge in state.relations if edge.producer.role == HVA and edge.relation != "GROUNDS"}
        assert directions == {("SUPPORTS", first, 1, support),
                              ("REFUTES", refs["other"].split("@")[0], 1, refutation)}
        assert [r["message_id"] for r in formal_reports(tx, CASE)] == reports
