"""Two-stage diagnosis through the actual SDK serializer, offline HTTP and SQLite."""

import json
from collections import Counter

import httpx
import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_runtime_evaluation import (
    CASE,
    GDA,
    HVA,
    RECORD_SAMPLE,
    WAIT,
    append_observation,
    diagnose,
    inconclusive,
    proposal,
    stored_pin,
)
from test_runtime_p2a import ABSTAIN
from test_structural_assertions_k4 import SCOPING, record_nodes

from anthill.entrypoints.application import recover_diagnosis_trace
from anthill.host.budget import BudgetResource
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def close(*refs):
    return "finish_diagnosis", {"results": list(refs)}


@pytest.mark.parametrize("reverse", [False, True])
async def test_batch_order_reuse_and_missing_receipt(tmp_path, monkeypatch, reverse):
    store = SQLiteDomainStore(tmp_path / "batch.db")
    wires = []
    invoke = OpenAIStructuredModel.invoke

    async def withhold_once(*args):
        *reply, materials = await invoke(*args)
        return (*reply, () if len(wires) == 4 else materials)

    monkeypatch.setattr(OpenAIStructuredModel, "invoke", withhold_once)

    def respond(ctx):
        n = len(wires)
        feedback = ctx["projection"]["feedback"]
        if n == 1:
            return [ABSTAIN]
        if n == 2:
            assert feedback[0]["status"] == "SAVED"
            batch = [ABSTAIN, close("R1")]
            return batch[::-1] if reverse else batch
        if n == 3:
            saved, denied = feedback[::-1] if reverse else feedback
            assert denied["reason_code"] == "RESULT_FEEDBACK_PENDING"
            assert saved["status"] == "UNCHANGED" and saved["result"] == "R1"
            return [ABSTAIN]
        if n == 4:
            assert "R1" in ctx["projection"]["material_refs"]
            return [close("R1")]
        if n == 5:
            assert feedback[0]["reason_code"] == "RESULT_FEEDBACK_PENDING"
            return [("finish", {"results": ["R1"]}), close("R99"), close()]
        assert n == 6 and all(item["outcome"] == "REJECTED" for item in feedback)
        assert feedback[1]["reason_code"] == "FINISH_PROPOSAL_REQUIRED"
        return [close("R1")]

    result, _ = await diagnose(store, monkeypatch, respond, submitted=wires)
    assert result.status == "ABSTAINED" and len(wires) == 6
    assert not result.diagnosis_result.results[0].locations
    assert sum(e["kind"] == "result_proposed" for e in result.diagnosis_trace) == 1


@pytest.mark.parametrize("second", ["", "another sample"])
async def test_device_progress_and_open_request_do_not_gate_completion(
    tmp_path, monkeypatch, second
):
    store = SQLiteDomainStore(tmp_path / "devices.db")
    turns = Counter()

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        feedback = ctx["projection"]["feedback"]
        if actor == SCOPING:
            if n == 1:
                return [read("ip addr"), read("ip addr", "OTHER")]
            if n == 2:
                return [RECORD_SAMPLE]
            if n == 3:
                return [record_nodes(["E1"], *({"id": d, "type": "device"} for d in captures))]
            if n == 4:
                assert feedback[0]["result"]["status"] == "UPDATED"
                return [("handoff", {"receiver": "GDA", "references": list(captures)})]
            return [WAIT]
        if n == 1:
            return [
                ("request", {"receiver": SCOPING, "instruction": "Check other peers."}),
                ABSTAIN,
            ]
        if n == 3:
            assert actor == GDA and ctx["outbound"] == ["Q1"]
            assert feedback[0]["reason_code"] == "COVERAGE_REVIEW"
            assert ctx["events"][0]["system"]["open_items"] == [
                {"item_id": f"I{i}", "scope": "DEVICE", "device": d,
                 "feature": None, "status": "PENDING"}
                for i, d in enumerate(sorted(captures), 1)
            ]
            return [close("R1")]
        assert n == 2 and actor == GDA
        progress = feedback[-1]["diagnostic_progress"]
        assert progress["known_devices"] == sorted(captures)
        assert progress["read_devices"] == (sorted(captures) if second else ["EXAMPLE"])
        assert progress["unread_devices"] == ([] if second else ["OTHER"])
        assert progress["pending_requests"] == ctx["outbound"] == ["Q1"]
        return [close("R1")]

    captures = {"EXAMPLE": {"ip addr": "EXAMPLE reaches OTHER"}, "OTHER": {"ip addr": second}}
    result, _, _ = await run_captures(store, monkeypatch, respond, captures, root=SCOPING)
    assert result.status == "ABSTAINED"
    [closed] = [e for e in result.diagnosis_trace if e["kind"] == "closed"]
    assert closed["outcome"] == "CANCELLED" and closed["reason_code"] == "CASE_TERMINAL"


@pytest.mark.parametrize(
    "mode", ["single", "multi", "partial", "conflict", "stale", "budget", "provider"]
)
async def test_saved_faults_on_wire_and_at_exit(tmp_path, monkeypatch, mode):
    store = SQLiteDomainStore(tmp_path / "results.db")
    turns, wires, pins = Counter(), [], []

    def request(pin):
        return "request", {"receiver": HVA, "hypothesis": pin, "instruction": "Check the state."}

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        feedback = ctx["projection"]["feedback"]
        if actor == HVA:
            if n == 1:
                return [RECORD_SAMPLE]
            if n == 2:
                return [
                    (
                        "record_claims",
                        {"claims": [{"statement": "State closed.", "sources": ["E1"]}]},
                    )
                ]
            [rid] = ctx["inbound"]
            if mode == "partial" and n == 4:
                return [inconclusive(rid, "Second mechanism unresolved."), WAIT]
            return [
                (
                    "report",
                    {
                        "request_id": rid,
                        "coverage": "FULL_MECHANISM",
                        "verdict": "SUPPORTED",
                        "references": ["C1"],
                        "reason": "The observed closure blocks the operation.",
                    },
                ),
                WAIT,
            ]
        assert actor == GDA
        if n == 1:
            append_observation(store)
            mechanisms = ["Closed input blocks receipt."]
            if mode in {"multi", "partial"}:
                mechanisms.append("Closed output blocks transmission.")
            return [
                (
                    "record_hypotheses",
                    {
                        "hypotheses": [
                            {"mechanism": text, "fault_targets": ["EXAMPLE"]} for text in mechanisms
                        ]
                    },
                ),
                RECORD_SAMPLE,
            ]
        if n == 2:
            pins.extend(feedback[0]["result"]["hypotheses"])
            return [request(pins[0]), WAIT]
        if n == 3 or (n == 5 and mode == "multi"):
            [report] = [e["message"] for e in ctx["events"] if "message" in e]
            name, args = proposal(report["hypothesis"], [report["message_id"]])
            if n == 5:
                args["summary"] = "Output is closed."
                args["locations"][0]["object"] = "output"
            elif mode == "multi":
                args["locations"].append({**args["locations"][0], "object": "input"})
            return [(name, args)]
        if mode == "provider" and n >= 4:
            return httpx.Response(503, json={"error": {"message": "offline failure"}})
        if n == 4:
            saved = json.loads(wires[-1]["messages"][-2]["content"])
            assert wires[-1]["messages"][-2]["role"] == "tool"
            assert saved["result"] == "R1" and saved["checks"]["result_admitted"]
            assert saved["saved_results"][0]["hypothesis"] == pins[0]
            progress = saved["diagnostic_progress"]
            assert progress["open_hypotheses"] == pins[1:]
            if mode == "multi":
                # The first result already explains the symptom, but another cause can still be verified.
                assert saved["explained_symptoms"] and not saved["unexplained_symptoms"]
                guidance = saved["guidance"]
                assert "additional independent causes" in guidance
                assert "observation availability" in guidance and "causal role" in guidance
                assert "only identified mechanisms" in guidance
                assert "all confirmed faults" in guidance
                prompt = next(m["content"] for m in wires[-1]["messages"] if m["role"] == "system")
                assert "相关设备承担的网络功能" in prompt and "因果作用" in prompt
                assert "当前状态与预期状态" in prompt and "故障的结果" in prompt
            [review] = progress["reviews"][pins[0]]
            assert review["verdict"] == "SUPPORTED" and review["applicable"]
            if mode == "single":
                [notice] = ctx["projection"]["diagnostic_coverage"]
                assert not notice["not_selected"] and not notice["open_requests"]
                assert "recorded candidates and requests only" in notice["guidance"]
                assert "review the overall diagnosis" in notice["guidance"]
                return [close("R1")]
            if mode == "conflict":
                action = proposal(pins[0], saved["saved_results"][0]["reports"])
                action[1]["summary"] = "Updated explanation of the closed input."
                repeat = {"mechanism": "Closed input blocks receipt.", "fault_targets": ["EXAMPLE"]}
                return [("record_hypotheses", {"hypotheses": [repeat]}), action]
            if mode == "stale":
                return [
                    ("revise_hypothesis", {"ref": pins[0], "mechanism": "Revised explanation."})
                ]
            return [request(pins[1]), WAIT]
        if mode == "conflict":
            if n == 5:
                assert feedback[0]["result"]["hypotheses"] == pins
                assert feedback[0]["result"]["status"] == "UNCHANGED"
                return [close("R1", "R2")]
            assert n == 6 and feedback[0]["reason_code"] == "FINISH_INCOMPATIBLE_RESULTS"
            return [close("R2")]
        if mode == "stale":
            if n == 5:
                return [close("R1")]
            if n == 6:
                assert feedback[0]["reason_code"] == "HYPOTHESIS_VERSION_NOT_CURRENT_OR_DELIVERED"
            return [WAIT]
        if n == 5:
            return [
                (
                    "save_diagnosis",
                    {
                        "kind": "PARTIAL",
                        "summary": "Output not verified.",
                        "sources": ["E1"],
                        "unresolved": ["Output state unknown."],
                    },
                )
            ]
        assert n == 6
        assert [r["result_ref"] for r in feedback[0]["saved_results"]] == ["R1", "R2"]
        if mode == "multi":
            prompt = next(m["content"] for m in wires[-1]["messages"] if m["role"] == "system")
            assert "独立或共同导致故障" in prompt and "重复认定为独立根因" in prompt
            assert "联合反事实推理" not in prompt and "提交所有仍然成立的 CONCLUDE" in prompt
            assert "结案前进行全局复核" in prompt and "尚未解释的重要异常" in prompt
        return [close("R1", "R2", "R1")]

    options = {"quotas": {BudgetResource.LLM_CALL: 6}} if mode == "budget" else {}
    result, _ = await diagnose(store, monkeypatch, respond, submitted=wires, **options)
    if mode in {"budget", "provider", "stale"}:
        assert result.status == "STOPPED" and result.diagnosis_result is None
        assert result.diagnostic_decision is None
        if mode == "budget":
            assert result.termination["reason_code"] == "BUDGET_EXHAUSTED"
        if mode == "provider":
            assert turns[GDA] == 6
            assert any(e["kind"] == "model_failure" for e in result.diagnosis_trace)
        recovered = recover_diagnosis_trace(SQLiteDomainStore(store.path, read_only=True), CASE)
        assert recovered["investigation_snapshot"] == result.investigation_snapshot
        valid = result.investigation_snapshot["verified_unselected_results"]
        assert [r["result_id"] for r in valid] == ([] if mode == "stale" else ["R1"])
        assert not any(e["kind"] == "finished" for e in result.diagnosis_trace)
        return
    assert result.status == "COMPLETED"
    rows = result.diagnosis_result.results
    expected = {"single": ["R1"], "conflict": ["R2"]}.get(mode, ["R1", "R2"])
    assert [r.result_id for r in rows] == expected
    assert result.diagnostic_decision == ("partial" if mode == "partial" else "complete")
    if mode == "multi":
        assert [len(r.locations) for r in rows] == [2, 1]
        assert [next(iter(r.mechanisms)) for r in rows] == [stored_pin(store, p) for p in pins]
    if mode == "partial":
        assert rows[0].decision == "CONCLUDE" and rows[1].decision == "PARTIAL"
        assert not rows[1].mechanisms and rows[1].unresolved


async def test_result_id_without_progress_cannot_acknowledge_save(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "stripped.db")
    invoke = OpenAIStructuredModel.invoke

    async def remove_progress(model, definition, context, tools, bound):
        reply = await invoke(model, definition, context, tools, bound)
        view = context["projection"]
        if "R1" in view["material_refs"]:
            message = view["native_history"][-1]
            body = json.loads(message["content"])
            del body["diagnostic_progress"]
            message["content"] = json.dumps(body)
        return reply

    monkeypatch.setattr(OpenAIStructuredModel, "invoke", remove_progress)
    result, _ = await diagnose(
        store, monkeypatch, lambda ctx: [close("R1") if ctx["projection"]["feedback"] else ABSTAIN]
    )
    assert result.termination["reason_code"] == "INVALID_INPUT_CONFIRMATION"
    assert not any(e["kind"] == "finished" for e in result.diagnosis_trace)
