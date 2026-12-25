"""PoS/Wink remains advisory on the real Host and scripted SDK wire."""

import json
from collections import Counter
from re import sub

import httpx
import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_host_read_loop import window
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, inconclusive, proposal

from anthill.host import loop
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def _has_wink(ctx):
    return bool(ctx.get("pos_wink") or
                ctx.get("repetition_feedback", {}).get("investigation_guidance"))


@pytest.mark.parametrize(
    "mode", ["off", "shadow", "assist", "capacity", "retry", "priority", "refute"],
)
async def test_repeated_verifier_batch_and_valid_next_read(tmp_path, monkeypatch, mode):
    store = SQLiteDomainStore(tmp_path / "case.db")
    seen = Counter()
    contexts = []
    reports = []
    attempted_support = False
    if mode == "priority":
        infer = loop._infer

        async def priority_arrives(prepared, attempt, invoke):
            if "pos_wink" in prepared.context:
                prepared.wink_current = lambda: False
            return await infer(prepared, attempt, invoke)

        monkeypatch.setattr(loop, "_infer", priority_arrives)

    def count_input(messages, _tools):
        if mode == "capacity" and "investigation_guidance" in json.dumps(messages):
            return 8192
        if mode == "capacity" and '"pos_wink"' in json.dumps(messages):
            return 8192
        return 100

    def respond(ctx):
        nonlocal attempted_support
        role = ctx["capability"]
        seen[role] += 1
        step = seen[role]
        feedback = ctx["projection"]["feedback"]
        if role == GDA:
            assert not _has_wink(ctx)
            if step == 1:
                return [hypotheses(1)]
            if step == 2:
                return [request("H1", "Verify which path is blocked."), WAIT]
            if ctx["outbound"]:
                return [WAIT]
            reports.extend(e["message"] for e in ctx["events"]
                           if e.get("message", {}).get("verdict"))
            if mode == "refute" and reports and not attempted_support:
                attempted_support = True
                return [proposal("H1", [reports[-1]["message_id"]])]
            if any(r["name"] == "save_diagnosis" and r["outcome"] == "EXECUTED" for r in feedback):
                return [("finish_diagnosis", {"results": ["R1"]})]
            return [("save_diagnosis", {"kind": "ABSTAIN", "reason": "Path is unresolved."})]
        assert role == HVA
        contexts.append(ctx)
        rid = ctx["inbound"][0]
        if step == 1:
            return [read("ip addr")]
        if step in {2, 3}:
            return [window(1, 1)]
        if step == 4 and mode == "retry":
            assert _has_wink(ctx)
            return httpx.Response(400, json={"error": {"code": "context_length_exceeded"}})
        read_step = 5 if mode == "retry" else 4
        if step == read_step:
            return [window(2, 2)]
        if mode == "refute":
            if step == 5:
                return [("record_evidence", {"observation_id": "O1", "line_ranges": [[2, 2]]})]
            if step == 6:
                return [("record_claims", {"claims": [{
                    "statement": "The second read confirms the link was open.",
                    "sources": ["E1"],
                    "refutes": [{"target": "H1@1", "reason": "The alleged blockage is absent."}],
                }]})]
            if step == 7:
                return [("report", {"request_id": rid, "references": ["C1"],
                                    "coverage": "PARTIAL", "verdict": "REFUTED",
                                    "reason": "The observed path was open."}), WAIT]
        return [inconclusive(rid, "A necessary condition remains unobserved."), WAIT]

    result, _, _ = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "archived data\nnew line\n"}},
        pos_wink=mode if mode in {"off", "shadow"} else "assist",
        provider_options={"provider_input_token_count": count_input},
    )
    assert result.status == "ABSTAINED"
    advised = [i for i, ctx in enumerate(contexts, 1) if _has_wink(ctx)]
    assert advised == ([4] if mode in {"assist", "retry", "refute"} else [])
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
    reads = [e for e in events if e.get("name") == "read_observation" and e["kind"] == "action"]
    assert len(reads) == 3 and all(e["outcome"] == "EXECUTED" for e in reads)
    marks = [e["pos_wink"] for e in events if e.get("pos_wink", {}).get("candidate")]
    assert len(marks) == (0 if mode == "off" else 1)
    delivered = [e for e in events if e.get("pos_wink_delivered")]
    assert len(delivered) == (1 if mode in {"assist", "refute"} else 0)
    if mode == "shadow":
        assert marks[0]["suppressed"] == "SHADOW_ONLY"
    if mode == "capacity":
        assert marks[0]["suppressed"] == "INPUT_CAPACITY"
    if mode == "priority":
        assert any(e.get("pos_wink_suppression") == "PRIORITY_OR_AUTHORITY_CHANGED" for e in events)
    if mode == "retry":
        assert sum(e["kind"] == "retry" and e.get("reason_code") == "LLM_INPUT_LIMIT"
                   for e in events) == 1
    if mode == "refute":
        assert [r["verdict"] for r in reports] == ["REFUTED"]
        assert any(e.get("name") == "save_diagnosis" and e.get("outcome") == "REJECTED"
                   for e in events)


async def test_shadow_and_off_have_the_same_complete_provider_wires(tmp_path, monkeypatch):
    async def run(mode):
        store = SQLiteDomainStore(tmp_path / f"{mode}.db")
        seen = Counter()
        wires = []

        def respond(ctx):
            role = ctx["capability"]
            seen[role] += 1
            step = seen[role]
            if role == GDA:
                if step == 1:
                    return [hypotheses(1)]
                if step == 2:
                    return [request("H1", "Verify which path is blocked."), WAIT]
                if any(r["name"] == "save_diagnosis" for r in ctx["projection"]["feedback"]):
                    return [("finish_diagnosis", {"results": ["R1"]})]
                return [("save_diagnosis", {"kind": "ABSTAIN", "reason": "Path is unresolved."})]
            if step == 1:
                return [read("ip addr")]
            if step in (2, 3):
                return [window(1, 1)]
            if step == 4:
                return [window(2, 2)]
            return [inconclusive(ctx["inbound"][0], "A necessary condition remains open."), WAIT]

        with monkeypatch.context() as stub:
            result, _, reads = await run_captures(
                store, stub, respond, {"EXAMPLE": {"ip addr": "archived data\nnew line\n"}},
                pos_wink=mode, submitted=wires,
            )
        with store.transaction(write=False) as tx:
            events = tx.diagnosis_events(CASE)
            budget = tx.budget(CASE)[1]
            metered = {str(key): budget.remaining(key) for key in budget.limits}
        usage = [row["payload"].get("usage_tokens") for row in events
                 if row["kind"] == "provider_response"]
        assert sum(bool(e.get("pos_wink", {}).get("candidate")) for e in events) == (
            mode == "shadow"
        )
        assert not any(e.get("pos_wink_delivered") for e in events)

        ids = {}

        def stable_id(match):
            return ids.setdefault(match[0], f"<id-{len(ids) + 1}>")

        # Native invocation IDs and communication IDs are generated anew in each run.
        normalized = [
            json.loads(sub(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])|m:[A-Za-z0-9_-]{12}",
                           stable_id, json.dumps(wire, sort_keys=True)))
            for wire in wires
        ]
        decision = result.diagnosis_result.diagnostic_decision if result.diagnosis_result else None
        return normalized, metered, usage, reads, result.status, decision

    assert await run("off") == await run("shadow")
