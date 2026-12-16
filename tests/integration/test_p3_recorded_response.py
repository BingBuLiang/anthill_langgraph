"""Current CLI replay binds recorded results to the original terminal action and protects old DBs."""

import asyncio
import json
from contextlib import closing
from hashlib import sha256
from sqlite3 import connect

import pytest

from anthill.case.records import CaseStatus
from anthill.entrypoints.cli import main
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_runtime_evaluation import CASE, diagnose


@pytest.mark.parametrize("tampered", [False, True], ids=["committed", "changed-action"])
async def test_recorded_response_is_replayed_only_for_its_committed_finish_action(
    tmp_path, monkeypatch, capsys, tampered,
):
    db = tmp_path / "state.sqlite3"
    store = SQLiteDomainStore(db)

    def respond(context):
        feedback = context["projection"]["feedback"]
        if not feedback:
            return [("save_diagnosis", {
                "kind": "ABSTAIN", "reason": "The observed records do not establish a cause.",
                "unresolved": ["The cause of the missing entry."],
            })]
        [draft] = feedback
        return [("finish_diagnosis", {
            "note": "Close without inferring a cause.",
            "results": [draft["result"]],
        })]

    result, wires = await diagnose(store, monkeypatch, respond)
    assert result.status is CaseStatus.ABSTAINED
    assert result.diagnosis_result is not None
    assert len(wires) == 2
    if tampered:
        with closing(connect(db)) as connection, connection:
            changed = connection.execute(
                "UPDATE diagnosis_events SET payload=json_set(payload,'$.action_digest',?) "
                "WHERE case_id=? AND json_extract(payload,'$.kind')='finished'",
                ("bad-audit", CASE),
            )
            assert changed.rowcount == 1

    signature = sha256(db.read_bytes()).digest()
    code = await asyncio.to_thread(main, [
        "resume", "--diagnosis", "--state-db", str(db), "--case-id", CASE,
    ])
    output = capsys.readouterr()
    assert sha256(db.read_bytes()).digest() == signature
    assert len(wires) == 2
    if tampered:
        assert code == 2 and "DIAGNOSIS_RESPONSE_AUDIT_MISMATCH" in output.err
        assert not output.out
    else:
        assert code == 0, output.err
        checkpoint = json.loads(output.out)
        assert checkpoint["checkpoint_status"] == "COMPLETE"
        assert checkpoint["diagnosis_result"] == result.diagnosis_result.model_dump(mode="json")
        assert checkpoint["diagnostic_decision"] == "abstain"
        assert checkpoint["result_applicability"] == "HISTORICAL_NETWORK_STATE_UNCHECKED"


@pytest.mark.parametrize("version", [13, 17, 19, 21, 25])
@pytest.mark.parametrize("execute", [False, True])
def test_legacy_recorded_database_cannot_be_projected_or_resumed_by_current_cli(
    tmp_path, capsys, version, execute,
):
    db = tmp_path / "archive.sqlite3"
    with closing(connect(db)) as connection, connection:
        connection.execute("CREATE TABLE recorded_archive (statement TEXT)")
        connection.execute("INSERT INTO recorded_archive VALUES ('original content')")
        connection.execute(f"PRAGMA user_version={version}")

    original = db.read_bytes()
    mode = "--export-graphs" if execute else "--diagnosis"
    args = ["resume", mode, "--state-db", str(db), "--case-id", CASE]
    assert main(args) == 2
    output = capsys.readouterr()
    assert f"unsupported SQLite schema version {version}" in output.err
    assert not output.out and original == db.read_bytes()
    assert list(tmp_path.iterdir()) == [db]
