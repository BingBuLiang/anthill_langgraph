"""Read-only indexes for the selected zero-cost historical regression witnesses."""
from collections import Counter
import json
import os
from pathlib import Path
import sqlite3

import pytest

from anthill.host.history import repetition_feedback
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


ARCHIVES = (
    ("014418-Q1", "restore_evidence", "ARCHIVE_RANGE_INVALID", 4),
    ("020051-Q1", "inspect_evidence", "POLICY_DENIED", 22),
    ("021935-Q1", "assert_structure", None, 23),
    ("024541-Q1", "finish", "CTBENCH_ANSWER_FIELDS", 40),
    ("030009-Q1", "report", "REPORT_EVALUATION_REQUIRED", 16),
    ("031158-Q1", "finish", "FINISH_EVALUATION_CITATIONS_MISMATCH", 1),
    ("031443-Q37", "read_cli", "POLICY_DENIED", 75),
    ("034058-Q37", "propose_result", "INVALID_ACTION", 79),
    ("042309-Q37", "read_cli", None, 117),
)


@pytest.fixture
def trace_root():
    root = os.environ.get("ANTHILL_TRACE_ROOT")
    if not root:
        pytest.skip("Set ANTHILL_TRACE_ROOT to the local CTBench archive root.")
    return Path(root).resolve()


@pytest.mark.parametrize(("entry", "tool", "reason", "expected"), ARCHIVES,
                         ids=[entry[0] for entry in ARCHIVES])
def test_archive_witness_is_present(trace_root, entry, tool, reason, expected):
    directory = trace_root / f"20261214-{entry}"
    db_path = directory / "state.sqlite3"
    assert db_path.is_file()
    with sqlite3.connect(db_path.as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        events = (json.loads(payload) for payload, in db.execute("SELECT payload FROM diagnosis_events"))
        witnesses = Counter((row.get("name"), row.get("reason_code")) for row in events if row["kind"] == "action")
    # Archive stops can leave a final request without a response.
    sdk = directory / "sdk"
    requests = {p.name.split("-")[0] for p in sdk.glob("*-request.json")}
    responses = {p.name.split("-")[0] for p in sdk.glob("*-response.json")}
    assert responses and responses <= requests
    assert (witnesses[tool, reason] if reason else sum(
        count for (name, _), count in witnesses.items() if name == tool
    )) == expected


def test_original_q37_denied_batch_produces_feedback(trace_root):
    archive = trace_root / "20261214-031443-Q37" / "state.sqlite3"
    assert archive.is_file()
    with sqlite3.connect(archive.as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        case, = db.execute("SELECT case_id FROM cases").fetchone()
        turns = [turn for turn, in db.execute("SELECT turn FROM model_turns WHERE reply IS NOT NULL ORDER BY rowid")]
    store = SQLiteDomainStore(archive, read_only=True)
    role = "diagnosis.scoping"
    with store.transaction(write=False) as tx:
        history = []
        for turn in turns[15:35]:
            actor, reply, finished = tx.turn(case, turn)
            actions = tx.actions(case, turn)
            assert actor == role and finished and len(actions) == 3
            assert all(row["name"] == "read_cli" and row["outcome"] == "REJECTED" for row in actions)
            history.append((reply, actions))
            hint = repetition_feedback(history, tx.turn_basis(case, turn), lambda t: tx.turn_basis(case, t),
                                       role=role, is_owner=True, has_request=False)
            if len(history) < 3:
                assert hint is None
            else:
                assert hint is not None, "the same failed CLI batch was not recognized"
                assert hint["kind"] == "REPEATED_TOOL_BATCH"
                assert ("HANDOFF" in hint["guidance"]) == (len(history) >= 5)
        assert len(history) == 20
