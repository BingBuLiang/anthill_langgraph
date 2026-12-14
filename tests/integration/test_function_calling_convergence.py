"""Native dispatch on private copies of the three frozen Q1 turns, without a provider."""
import json
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest
from test_q1_result_contract import _archived_save_args
from test_runtime_evaluation import CASE, diagnose

from anthill.agents.registry import AgentRoleRegistry
from anthill.evidence.epochs import current_epochs
from anthill.host.dispatch import dispatch
from anthill.host.executor import runtime_hooks
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("number,column", [(77, 3524), (79, 3494), (80, 3494)])
@pytest.mark.parametrize("migrate", [False, True])
def test_q1_frozen_dispatch(tmp_path, monkeypatch, number, column, migrate):
    archive = Path(__file__).parents[2] / ".anthill/ctbench/20261214-232629-Q1-error"
    if not archive.is_dir():
        pytest.skip("Local frozen Q1 SDK archive unavailable")
    path = tmp_path / "state.sqlite3"
    for src in archive.glob("state.sqlite3*"):
        (shutil.copytree if src.is_dir() else shutil.copyfile)(src, tmp_path / src.name)
    wire = json.loads((archive / f"sdk/{number:04}-response.json").read_text())
    raw = wire["body"]["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
    with sqlite3.connect(path) as con:
        cid, case = con.execute("SELECT case_id,payload FROM cases").fetchone()
        events = [(i, json.loads(x)) for i, x in con.execute(
            "SELECT sequence,payload FROM diagnosis_events ORDER BY sequence"
        )]
        turns = [e["turn"] for _, e in events if e["kind"] == "invoked"]
        turn = turns[number - 1]
        cut = next(i for i, e in events if e["kind"] == "action" and e["turn"] == turn)
        recorded = [e for _, e in events if e["kind"] == "provider_response"][number - 1]
        when = datetime.fromisoformat(recorded["recorded_at"]).timestamp()
        monkeypatch.setattr("anthill.host.dispatch.time", lambda: when)
        con.execute("DELETE FROM diagnosis_events WHERE sequence>=?", (cut,))
        con.execute("UPDATE cases SET revision=1,payload=?", (
            json.dumps(dict(json.loads(case), status="RUNNING", revision=1)),))
        ledger = json.loads(con.execute("SELECT payload FROM budget_ledgers").fetchone()[0])
        for later in turns[number:]:
            for k, value in ledger["completed"].pop(later).items():
                ledger["used"][k] -= value
            con.execute("DELETE FROM model_turns WHERE turn=?", (later,))
        con.execute("UPDATE budget_ledgers SET revision=revision-?,payload=?",
                    (2 * len(turns[number:]), json.dumps(ledger)))
        con.execute("UPDATE instances SET status='SUSPENDED'")
        con.execute("UPDATE instances SET status='RUNNING',ready=1 WHERE capability='diagnosis.general'")
        if number == 77:
            con.execute("UPDATE instances SET status='RUNNING',ready=2 WHERE capability='diagnosis.verifier'")
        reply = json.loads(con.execute("SELECT reply FROM model_turns WHERE turn=?", (turn,)).fetchone()[0])
        fn = reply["tool_calls"][0]["function"]
        assert fn["name"] == "propose_result" and fn["arguments"] == raw
        fn["name"] = "save_diagnosis"
        if migrate:
            # Fixture-only transcription of the known misplaced closing delimiters.
            old = json.loads(raw.replace(', "explained_symptoms"', '}], "explained_symptoms"')[:-1])
            [mechanism] = old.pop("selected")
            for symptom in old["explained_symptoms"]:
                assert symptom.pop("hypotheses") == [mechanism["hypothesis"]]
            fn["arguments"] = json.dumps(_archived_save_args(old | mechanism))
        con.execute("UPDATE model_turns SET finished=0,reply=? WHERE turn=?", (json.dumps(reply), turn))
    con.close()
    store = SQLiteDomainStore(path)
    roles = AgentRoleRegistry.from_package()
    with store.transaction() as tx:
        hooks = runtime_hooks(roles=roles, store=store, read_gateway=None, capabilities=None,
                              epochs=current_epochs(tx, cid), allow_model_raw_output=True)
        hooks.pop("project")
        hooks.pop("select_tools")
        result = dispatch(tx, cid, turn, 0, roles=roles, **hooks)
        saved = [e for e in tx.diagnosis_events(cid) if e["kind"] == "result_proposed"]
        if migrate:
            assert result["outcome"] == "EXECUTED", result
            [entry] = saved
            assert result["status"] == "SAVED"
            assert entry["ref"] == result["result"]
            assert entry["proposal"]["reports"] == mechanism["reports"]
            assert entry["proposal"]["summary"] == old["summary"]
        else:
            assert not saved and result["reason_code"] == "json_invalid"
            [issue] = result["detail"]
            assert (issue["line"], issue["column"]) == (1, column)
            assert issue["stage"] == "TOOL_ARGUMENT_VALIDATION"
            assert "Resend" in issue["message"] and "CORE_SW" not in str(issue)


@pytest.mark.parametrize("failure", [True, False])
async def test_empty_write_does_not_renew_quiescence(tmp_path, monkeypatch, failure):
    store = SQLiteDomainStore(tmp_path / "empty.db")
    node = {"id": "boundary", "type": "unknown"}
    support = {"basis": "unresolved", "sources": ["task:question"], "note": "Device ownership unknown."}
    submitted = []
    def respond(ctx):
        submitted_node = {} if len(submitted) == 2 and failure else node
        return [("record_topology", {**support, "nodes": [submitted_node]}), ("wait", {})]

    await diagnose(store, monkeypatch, respond, submitted=submitted)
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        assert len([e for e in events if e["kind"] == "quiescence"]) == 1
        assert len(submitted) == 2
        writes = [e["result"] for e in events if e.get("name") == "record_topology"]
        assert writes[0]["status"] == "UPDATED" and writes[0]["_operations"][0]["changed"]
        assert writes[1]["status"] == ("FAILED" if failure else "UNCHANGED")


async def test_sdk_json_error_is_actionable_without_echoing_arguments(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "json-error.db")
    wires = []
    raw = '{"summary":"private-token"\n!}'

    def respond(ctx):
        return [("save_diagnosis", {})] if len(wires) == 1 else [("wait", {})]

    def corrupt_first_reply(ctx, payload):
        if len(wires) == 1:
            [call] = payload["choices"][0]["message"]["tool_calls"]
            call["function"]["arguments"] = raw

    await diagnose(store, monkeypatch, respond, submitted=wires, wire_reply=corrupt_first_reply)
    [reply] = [m for m in wires[1]["messages"] if m["role"] == "tool"]
    assert "private-token" not in reply["content"]
    feedback = json.loads(reply["content"])
    assert feedback["reason_code"] == "json_invalid"
    [issue] = feedback["detail"]
    assert (issue["line"], issue["column"]) == (2, 1)
    assert issue["stage"] == "TOOL_ARGUMENT_VALIDATION"
    assert "Resend" in issue["message"]
    with store.transaction(write=False) as tx:
        assert not any(e["kind"] == "result_proposed" for e in tx.diagnosis_events(CASE))
        actor = json.loads(wires[0]["messages"][-1]["content"])["instance_handle"]
        assert tx.history(CASE, actor)[0][0]["tool_calls"][0]["function"]["arguments"] == raw
