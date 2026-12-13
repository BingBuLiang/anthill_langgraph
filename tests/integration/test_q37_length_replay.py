"""Replay Q37's archived length response, not the diagnosis or any model inference."""

import sqlite3
from hashlib import sha256
from json import dumps, loads
from os import environ
from pathlib import Path

import httpx
import pytest
from test_interaction_c0_native_wire import response
from test_runtime_evaluation import CASE, GDA, OfflineEnvironment, feedback_from_wire
from test_runtime_p2a import ABSTAIN, finish
from test_runtime_provider import KEY, install_transport

from anthill.case.application import VerificationCaseApplication
from anthill.case.commands import StartDiagnosisCommand
from anthill.case.records import CaseStatus
from anthill.host.resources import BudgetResource
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("truncate_again", [False, True])
async def test_archived_length_response_gets_one_metered_correction(
    tmp_path, monkeypatch, truncate_again,
):
    default = Path(__file__).resolve().parents[2] / ".anthill/ctbench/20261214-042309-Q37"
    trace = Path(environ.get("ANTHILL_Q37_LENGTH_TRACE", default)).resolve()
    if not trace.is_dir() and "ANTHILL_Q37_LENGTH_TRACE" not in environ:
        pytest.skip("Set ANTHILL_Q37_LENGTH_TRACE to the 042309 Q37 archive.")
    with sqlite3.connect((trace / "state.sqlite3").as_uri() + "?immutable=1", uri=True) as db:
        bound = loads(db.execute("SELECT limits FROM cases").fetchone()[0])["token_bound"]
    archive = loads((trace / "sdk/0039-response.json").read_bytes())
    body = dumps(archive["body"], ensure_ascii=False, separators=(",", ":")).encode()
    assert sha256(body).hexdigest() == archive["body_sha256"]
    [choice] = archive["body"]["choices"]
    usage = archive["body"]["usage"]
    assert choice["finish_reason"] == "length" and usage["completion_tokens"] == 6000
    assert usage["total_tokens"] == 70150
    wires = []

    async def upstream(request):
        wire = loads(request.content)
        ctx = loads(wire["messages"][-1]["content"])
        wires.append(wire)
        if len(wires) == 1 or truncate_again:
            return httpx.Response(archive["http_status"], content=body,
                                  headers={"Content-Type": "application/json"})
        if len(wires) == 2:
            return response(ABSTAIN)
        return response(finish(feedback_from_wire(ctx, wire)))

    install_transport(monkeypatch, upstream)
    path = tmp_path / "replay.sqlite3"
    app = VerificationCaseApplication(
        environment=OfflineEnvironment(), domain_store=SQLiteDomainStore(path), root=GDA,
        workbench_enabled=False,
        model_factory=lambda trace, roles: OpenAIStructuredModel(
            trace, roles=roles, model="mock", api_key=KEY,
            base_url="https://mock.invalid/v1", context_limit_tokens=bound,
        ),
    )
    result = await app.start(StartDiagnosisCommand(
        case_id=CASE, scenario_id="offline",
        question="Destination 192.0.2.10 is unreachable from EXAMPLE.",
    ))
    assert len(wires) == (2 if truncate_again else 3)
    assert all(w["max_tokens"] == 6000 for w in wires)
    assert [m["role"] for m in wires[1]["messages"]] == ["system", "user"]
    [notice] = loads(wires[1]["messages"][-1]["content"])["events"]
    assert notice["system"]["reason_code"] == "OUTPUT_TRUNCATED"
    assert "concise next action" in notice["system"]["guidance"]
    assert result.status == (CaseStatus.STOPPED if truncate_again else CaseStatus.ABSTAINED)
    with SQLiteDomainStore(path).transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        failures = [e for e in log if e["kind"] == "model_failure"]
        assert len(failures) == (2 if truncate_again else 1)
        assert sum(e["kind"] == "retry" for e in log) == 1
        for event in failures:
            assert event["finish_reason"] == "length"
            assert tx.turn(CASE, event["turn"])[1:] == (None, True)
            assert not tx.actions(CASE, event["turn"])
        ledger = tx.budget(CASE)[1]
        assert ledger.used[BudgetResource.LLM_CALL] == len(wires)
        assert ledger.used[BudgetResource.LLM_TOKEN] == (
            len(failures) * usage["total_tokens"] + (len(wires) - len(failures)) * 25
        )
