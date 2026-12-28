import csv
import json
import subprocess
from collections import Counter
from pathlib import Path

import httpx
import pytest
from test_runtime_evaluation import CASE, HVA, RECORD_SAMPLE, WAIT, append_observation, diagnose

from anthill.case.records import OutputSpec
from anthill.contracts.errors import ContractViolation
from anthill.entrypoints.application import finalize_diagnosis
from anthill.host import dispatch, loop
from anthill.host.budget import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from scripts.run_ctbench import recover_interrupted_run

READ = ("read_observation", {"observation_id": "O1", "line_range": [1, 1]})
OUTPUT = OutputSpec(
    format="LINE_RECORDS",
    delimiter=";",
    one_fault_per_line=True,
    fields=("fault-node", "fault-port", "fault-reason"),
    adapter_options={"fault-port": ("shutdown",)},
)


def hypothesis(i):
    return "update_hypothesis", {
        "hypotheses": [{"mechanism": f"Port Gi{i} closed.", "fault_targets": ["EXAMPLE"]}]
    }


def request(i):
    return "request", {"receiver": HVA, "hypothesis": f"H{i}@1", "instruction": f"Check Gi{i}."}


def save(i):
    return "save_diagnosis", {
        "kind": "CONCLUDE",
        "hypothesis": f"H{i}@1",
        "summary": f"Port Gi{i} closed.",
        "locations": [
            {
                "device": "EXAMPLE",
                "object": f"Gi{i}",
                "fault_kind": "OPERATIONAL",
                "sources": ["E1"],
                "outputs": [{"fault_port": f"Gi{i}", "fault_reason": "shutdown"}],
            }
        ],
    }


PARTIAL = {
    "reason": "No capture available for the remaining port and no alternate source.",
    "unresolved": ["Gi3 state unknown."],
}


@pytest.mark.parametrize(
    "mode",
    [
        "complete",
        "partial",
        "hva",
        "provider",
        "timeout",
        "stalled",
        "external",
        "stale",
        "unsaved",
        "budget",
        "saved_gap",
    ],
)
async def test_delivery(tmp_path, monkeypatch, mode):
    store = SQLiteDomainStore(tmp_path / "state.sqlite3")
    turns = Counter()

    def respond(ctx):
        actor = ctx["instance_handle"]
        turns[actor] += 1
        n = turns[actor]
        feedback = ctx["projection"]["feedback"]
        if n > 24:
            pytest.fail("Case did not stop")
        if ctx["capability"] == HVA:
            (rid,) = ctx["inbound"]
            i = int(rid[1:])
            if mode == "hva" and i == 2:
                return httpx.Response(400, json={"error": {"message": "unavailable"}})
            if n == 1:
                return [READ]
            if n == 2:
                return [
                    (
                        "update_claim",
                        {"claims": [{"statement": f"Gi{i} closed.", "sources": ["E1"]}]},
                    )
                ]
            return [
                (
                    "report",
                    {
                        "request_id": rid,
                        "coverage": "FULL_MECHANISM",
                        "verdict": "SUPPORTED",
                        "references": [f"C{i}@1"],
                        "reason": "Closed port blocks traffic.",
                    },
                ),
                WAIT,
            ]
        if n == 1:
            append_observation(store, data=b"Gi1 closed, Gi2 closed")
            return [READ, hypothesis(1), hypothesis(2)]
        if n == 2:
            return [RECORD_SAMPLE]
        if n == 3:
            return [request(1), WAIT]
        if n == 4:
            return [request(2), save(1), save(1), save(2), WAIT]
        if n == 5:
            assert [row["status"] for row in feedback[1:4]] == ["SAVED", "UNCHANGED", "FAILED"]
            with store.transaction(write=False) as tx:
                assert tx.get(CASE).status == "RUNNING"
                assert tx.saved_result(CASE, "R1") and not tx.saved_result(CASE, "R2")
            assert ctx["projection"]["current_result_ref"] == "R1"
            if mode == "timeout":
                monkeypatch.setattr(loop, "time", lambda: float("inf"))
                monkeypatch.setattr(dispatch, "time", loop.time)
                return [save(2)]
            if mode == "hva":
                return [("finish_diagnosis", {"results": ["R1"], **PARTIAL})]
            if mode not in {"unsaved", "stalled"}:
                return [save(2)] + ([hypothesis(3)] if mode == "partial" else [])
        if mode == "unsaved" and n == 5:
            assert any(e.get("message", {}).get("verdict") == "SUPPORTED" for e in ctx["events"])
        if mode == "stalled":
            return [save(1)]
        if mode in {"unsaved", "provider"}:
            return httpx.Response(503, json={"error": {"message": "unavailable"}})
        if mode == "saved_gap":
            if n == 6:
                return [
                    (
                        "save_diagnosis",
                        {
                            "kind": "PARTIAL",
                            "summary": "Two ports are closed.",
                            "sources": ["E1"],
                            "unresolved": PARTIAL["unresolved"],
                        },
                    )
                ]
            if n == 7:
                return [("finish_diagnosis", {"results": ["R1", "R2", "R3"]})]
            assert n == 8 and feedback[0]["status"] == "FAILED"
            return [
                ("finish_diagnosis", {"results": ["R1", "R2", "R3"], "reason": PARTIAL["reason"]})
            ]
        if mode == "stale":
            if n == 6:
                return [
                    (
                        "update_hypothesis",
                        {"hypotheses": [{"ref": "H2@1", "mechanism": "Revised cause."}]},
                    )
                ]
            return [WAIT]
        if mode == "partial":
            if n == 6:
                return [request(3)]
            if n == 7:
                return [("finish_diagnosis", {"results": ["R1", "R2"]})]
            if n == 8:
                assert feedback[0]["status"] == "FAILED"
                return [("finish_diagnosis", {"results": ["R1"], **PARTIAL})]
            assert n == 9 and feedback[0]["status"] == "FAILED" and "R2" in str(feedback)
            return [("finish_diagnosis", {"results": ["R1", "R2"], **PARTIAL})]
        assert n == 6
        assert [r["result_ref"] for r in ctx["projection"]["submitted_results"]] == ["R1", "R2"]
        with pytest.raises(ContractViolation, match="EXECUTION_ALREADY_RUNNING"):
            recover_interrupted_run(tmp_path, "QUESTION_TIMEOUT")
        return [("finish_diagnosis", {"results": ["R1", "R2", "R1"]})]

    if mode == "external":
        invoke = loop._invoke

        async def interrupted(*args):
            with store.transaction(write=False) as tx:
                if tx.saved_result(CASE, "R2"):
                    raise RuntimeError("worker exited")
            return await invoke(*args)

        monkeypatch.setattr(loop, "_invoke", interrupted)
        with pytest.raises(RuntimeError, match="worker exited"):
            await diagnose(store, monkeypatch, respond, output_spec=OUTPUT)
        with pytest.raises(RuntimeError, match="uncommitted"):
            with store.transaction() as tx:
                tx.save_result(CASE, tx.execution(CASE)[0], {"kind": "CONCLUDE"}, "not-committed")
                raise RuntimeError("uncommitted")
        subprocess.run(
            [
                "bash",
                "-c",
                "source scripts/run_public_revision.sh; "
                'record_result "$1/results.csv" 1 "$1" 124 start end',
                "runner",
                str(tmp_path),
            ],
            check=True,
            cwd=Path(__file__).resolve().parents[2],
        )
        result = finalize_diagnosis(SQLiteDomainStore(store.path, read_only=True), CASE)
        payload = json.loads((tmp_path / f"{tmp_path.name}.json").read_text())
        assert payload["rendered_answer"] == result.rendered_answer
        assert not result.termination["excluded"]
        assert not any(e.get("ref") == "R3" for e in result.diagnosis_trace)
        with (tmp_path / "results.csv").open() as stream:
            assert next(csv.reader(stream))[1] == "EXAMPLE;Gi1;shutdown | EXAMPLE;Gi2;shutdown"
    else:
        options = {"quotas": {BudgetResource.LLM_CALL: 8}} if mode == "budget" else {}
        result, _ = await diagnose(store, monkeypatch, respond, output_spec=OUTPUT, **options)

    expected = ["EXAMPLE;Gi1;shutdown"]
    if mode in {"complete", "partial", "provider", "external", "saved_gap"}:
        expected.append("EXAMPLE;Gi2;shutdown")
    assert result.rendered_answer.splitlines() == expected
    assert result.diagnostic_decision == ("complete" if mode == "complete" else "partial")
    if mode in {"complete", "partial", "hva", "saved_gap"}:
        assert result.status == "COMPLETED" and result.termination["kind"] == "finished"
        if mode != "complete":
            assert result.diagnosis_result.partial_reason == PARTIAL["reason"]
            gaps = (
                result.diagnosis_result.unresolved or result.diagnosis_result.results[-1].unresolved
            )
            assert list(gaps) == PARTIAL["unresolved"]
        if mode == "hva":
            assert any(e["kind"] == "agent_failed" for e in result.diagnosis_trace)
    else:
        assert result.status == "STOPPED" and result.termination["finalized_by"] == "HOST"
        assert (
            result.termination["reason_code"]
            == {
                "budget": "BUDGET_EXHAUSTED",
                "stalled": "EXECUTION_LOOP_STALLED",
                "provider": "PROVIDER_ERROR",
                "unsaved": "PROVIDER_ERROR",
                "timeout": "CASE_DEADLINE_REACHED",
                "external": "QUESTION_TIMEOUT",
                "stale": "GLOBAL_QUIESCENCE",
            }[mode]
        )
        if mode == "stale":
            assert "HYPOTHESIS_VERSION" in result.termination["excluded"]["R2"]
    assert recover_interrupted_run(tmp_path, "PROCESS_EXIT_137") == result
    assert finalize_diagnosis(SQLiteDomainStore(store.path, read_only=True), CASE) == result


@pytest.mark.parametrize("active", [True, False])
async def test_empty_delivery(tmp_path, monkeypatch, active):
    store = SQLiteDomainStore(tmp_path / "state.sqlite3")

    def respond(ctx):
        if not active:
            return [WAIT]
        if not ctx["projection"]["feedback"]:
            return [("finish_diagnosis", {"results": [], "reason": "No captures."})]
        assert ctx["projection"]["feedback"][0]["status"] == "FAILED"
        return [("finish_diagnosis", {"results": [], **PARTIAL})]

    result, _ = await diagnose(store, monkeypatch, respond, output_spec=OUTPUT)
    assert result.rendered_answer == ""
    if active:
        assert result.diagnostic_decision == "partial" and not result.diagnosis_result.results
    else:
        assert result.status == "STOPPED" and result.diagnosis_result is None
        assert result.termination["reason_code"] == "GLOBAL_QUIESCENCE"
