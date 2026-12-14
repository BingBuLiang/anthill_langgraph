"""Bounded REPORT turns and assignment-specific tools on the production Mock SDK wire."""

from collections import Counter

import pytest
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose
from test_structural_assertions_k4 import StructuralEnvironment, archive_raw

from anthill.case.records import CaseStatus
from anthill.host.budget import DEFAULT_QUOTAS
from anthill.host.report_authority import formal_reports
from anthill.host.resources import BudgetResource as Budget
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

PROPOSE = ("record_hypotheses", {"hypotheses": [{
    "mechanism": "A closed gate blocks the path.",
    "rationale": "Check the current gate state.", "fault_targets": ["EXAMPLE"],
}]})


def report_schema(wire):
    [schema] = [t["function"]["parameters"] for t in wire["tools"]
                if t["function"]["name"] == "report"]
    return schema


@pytest.mark.parametrize(("verdict", "mode", "limit"), [
    ("UNDETERMINED", "correct", 20),
    ("SUPPORTED", "partial", 20),
    ("REFUTED", "guard", 20),
    ("UNDETERMINED", "repeat", 20),
    ("PROVISIONAL", "advance", 20),
    ("UNDETERMINED", "last", 8),
    ("UNDETERMINED", "exhausted", 7),
])
async def test_assignment_repeated_whole_search_turns(
    tmp_path, monkeypatch, verdict, mode, limit,
):
    store = SQLiteDomainStore(tmp_path / "report.db")
    turns, wires, menus, searches = Counter(), [], [], []
    source, citations = [], []

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        feedback = ctx["workbench"]["feedback"]
        if role == GDA:
            if n == 1:
                return [PROPOSE]
            if n == 2:
                targets = feedback[0]["result"]["hypotheses"]
                return [("request", {"content": "Check independently.", "targets": targets}), WAIT]
            return [WAIT]
        assert role == HVA
        if not ctx["inbound"]:
            assert "report" not in menus[-1]
            return [WAIT]
        schema = report_schema(wires[-1])
        assert set(schema["properties"]) == {"reviews", "request_id"}
        assert schema["required"] == ["reviews"] and not schema["additionalProperties"]
        assert not {"if", "then", "else"} & schema.keys()
        row = schema["properties"]["reviews"]["items"]
        assert "target_ref" not in row["required"]
        assert set(row["properties"]["verdict"]["enum"]) == {
            "SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED",
        }
        if n == 1:
            ref = archive_raw(store, text="gate open\n" * 12)
            source.append(ref)
            return [("read_observation", {"observation": ref, "lines": [1, 1]})]
        if n == 2:
            citations.append(feedback[0]["result"]["material_ref"])
            searches.extend(("search_observations", {"observations": source, "query": needle})
                            for needle in ("gate", "missing"))
        if ctx.get("report_opportunity", {}).get("reason_code") == "CASE_CLOSING_RESERVE":
            assert mode in {"last", "exhausted"} and menus[-1] == {"report"}
            if mode == "exhausted":
                return searches  # Even the last review cannot execute a search.
            return [("report", {"reviews": [{
                "coverage": "PARTIAL", "verdict": verdict, "references": [],
                "reason": "Only the first gate was checked.",
            }]})]
        if n <= 5:
            assert "report_opportunity" not in ctx and "search_observations" in menus[-1]
            if n in (4, 5):
                pages = [e["result"] for e in feedback]
                assert all(r["status"] == "REUSED_QUERY" and not r["new_material"] for r in pages)
                assert pages[0]["next_cursor"] and "next_cursor as cursor" in pages[0]["guidance"]
                assert pages[1]["next_cursor"] is None
                assert "No next page" in pages[1]["guidance"]
                if n == 5 and mode == "advance":
                    name, args = searches[0]
                    return [(name, {**args, "cursor": pages[0]["next_cursor"]})]
            return searches
        body = {"reviews": [{
            "coverage": "PARTIAL", "verdict": verdict,
            "references": citations if verdict in ("SUPPORTED", "REFUTED") else [],
            "reason": "Only the first gate was checked. The remaining path is uncertain.",
        }]}
        if n == 6 and mode != "advance":
            assert menus[-1] == {"report"}
            offer = ctx["report_opportunity"]
            assert offer["reason_code"] == "REPEATED_SEARCH"
            assert all(s in offer["guidance"] for s in ("PARTIAL", "REFUTED", "UNDETERMINED"))
            if mode == "correct":
                return [("report", {**body, "content": "Misplaced."})]
            if mode in ("guard", "repeat"):
                return searches
        else:
            assert "report_opportunity" not in ctx and "search_observations" in menus[-1]
            if mode == "advance":
                assert n == 6 and feedback[0]["result"]["status"] == "OK"
                assert feedback[0]["result"]["matches"][0]["line"] == 11
            elif mode in ("guard", "repeat"):
                if n == 7:
                    assert all(e["reason_code"] == "REPORT_REQUIRED" for e in feedback)
                if mode == "repeat" and n < 11:
                    return searches
            else:
                [issue] = feedback[0]["detail"]
                assert issue["field_path"] == ("content" if n == 7 else "references")
                assert "Allowed fields on $: request_id, reviews." in issue["message"]
                if n == 7:
                    return [("report", {**body, "references": citations})]
                assert n == 8
        return [("report", body)]

    result, _ = await diagnose(
        store, monkeypatch, respond, submitted=wires, menus=menus, allow_model_raw_output=True,
        environment=StructuralEnvironment(),
        quotas={**DEFAULT_QUOTAS, Budget.LLM_CALL: limit, Budget.LLM_REGULAR_CALL: limit},
    )
    assert result.status == CaseStatus.STOPPED and result.diagnosis_result is None
    assert menus.count({"report"}) == int(mode != "advance")
    with store.transaction(write=False) as tx:
        used = tx.budget(CASE)[1].used
        assert used[Budget.LLM_CALL] == used[Budget.LLM_REGULAR_CALL] == len(wires) <= limit
        assert used[Budget.LLM_TOKEN] == len(wires) * 25
        reports = list(formal_reports(tx, CASE))
        if mode == "exhausted":
            assert len(wires) == limit and not reports
        else:
            [report] = reports
            [review] = report["reviews"]
            assert (review["verdict"], review["coverage"]) == (verdict, "PARTIAL")
            if mode == "last":
                assert len(wires) == limit


async def test_mixed_and_ordinary_request_schemas_follow_the_open_assignments(
    tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "mixed.db")
    turns, wires, ids = Counter(), [], []

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == GDA:
            if n == 1:
                return [PROPOSE]
            if n == 2:
                target = ctx["workbench"]["feedback"][0]["result"]["hypotheses"]
                return [
                    ("request", {"receiver": HVA, "content": "What else is unknown?"}),
                    ("request", {"targets": target, "content": "Check the target."}),
                    WAIT,
                ]
            return [WAIT]
        if n == 1:
            ordinary, formal = [e["message"] for e in ctx["events"]]
            ids.extend((ordinary["message_id"], formal["message_id"]))
            schema = report_schema(wires[-1])
            assert "request_id" in schema["required"]
            assert schema["then"]["properties"]["request_id"]["enum"] == ids[1:]
            assert schema["else"]["properties"]["request_id"]["enum"] == ids[:1]
            return [("report", {"request_id": ids[1], "reviews": [{
                "target_ref": formal["targets"][0], "coverage": "PARTIAL",
                "verdict": "UNDETERMINED", "references": [], "reason": "No current records.",
            }]})]
        if n == 2:
            assert ctx["inbound"] == ids[:1]
            schema = report_schema(wires[-1])
            assert set(schema["properties"]) == {"request_id", "content", "references"}
            assert schema["required"] == ["content"]
            return [("report", {"content": "The gate state is unknown."}), WAIT]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    with store.transaction(write=False) as tx:
        assert [r["request_id"] for r in formal_reports(tx, CASE)] == ids[1:]
        assert [e["request_id"] for e in tx.diagnosis_events(CASE)
                if e.get("outcome") == "REPORTED"] == ids[::-1]
