"""Check the real Q37 witness without making the old Case a v14 Case."""

import json
import os
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest

from anthill.case.records import TaskContract
from anthill.contracts.errors import ContractViolation
from anthill.ctbench.session import CTBenchReadPolicy, capture_commands
from anthill.evidence.observations import ObservationRecord
from anthill.evidence.raw_outputs import RawOutputStore
from anthill.host.permissions import ReadPermissionPolicy
from anthill.infrastructure.storage.sqlite_schema import SCHEMA_VERSION
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.reads import ReadRequest


def test_supplemental_ospf_witness_uses_real_same_actor_receipts_and_static_bytes():
    repo = Path(__file__).resolve().parents[2]
    local = repo / ".anthill/ctbench"
    run = Path(os.environ.get("ANTHILL_KC_Q37_WITNESS", local / "20261209-213252-Q37")).resolve()
    frozen = Path(os.environ.get(
        "ANTHILL_KC_Q37_STATIC",
        local / "c0-p7-live-20261209/source/CTBench_question/37",
    ))
    db_path = run / "state.sqlite3"
    if not db_path.is_file() or not frozen.is_dir():
        pytest.skip("The optional local supplemental Q37 and frozen capture artifacts are unavailable")
    wal = db_path.with_name(db_path.name + "-wal")
    assert not wal.exists() or wal.stat().st_size == 0
    db_sha = sha256(db_path.read_bytes()).hexdigest()
    with pytest.raises(ContractViolation, match=f"unsupported SQLite schema version 13; expected {SCHEMA_VERSION}"):
        SQLiteDomainStore(db_path, read_only=True)
    # An immutable evidence inspection, deliberately NOT normal v14 Case loading.
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        cases = db.execute("SELECT payload FROM cases").fetchall()
        assert len(cases) == 1
        archive = json.loads(cases[0][0])
        case_id = archive["case_id"]
        # Inspect only the historical read grant and original reported symptoms.
        frozen_task = archive["task"]
        task = TaskContract(**{key: frozen_task[key] for key in (
            "question", "readable_devices", "denied_read_devices", "allowed_operations",
            "denied_operations", "allowed_config_sections", "denied_config_sections", "revision",
        ) if key in frozen_task}, goal={"symptoms": [
            {key: item[key] for key in ("symptom_id", "description", "object_hints") if key in item}
            for item in frozen_task["goal"]["symptoms"]
        ]})
        trace = [
            json.loads(payload) for (payload,) in db.execute(
                "SELECT payload FROM diagnosis_events WHERE case_id = ? ORDER BY sequence", (case_id,),
            )
        ]
        def witness(payload):
            # Inspect the historical receipt without opening the journal for migration.
            row = json.loads(payload)
            req = row["request"]
            assert req["operation"] == "READ_CLI" and set(req["args"]) == {"command"}
            row["request"] = ReadRequest(
                request_id=req["request_id"], case_id=req["case_id"], device=req["device"],
                command=req["args"]["command"], task_ref=req.get("task_ref"),
            )
            return ObservationRecord.model_validate({
                k:v for k,v in row.items() if k not in {"normalization_status","normalization_error"}
            })

        observations = {
            observation.observation_id: observation
            for (payload,) in db.execute("SELECT payload FROM observations WHERE case_id = ?", (case_id,))
            for observation in (witness(payload),)
        }
        invalidated = {ref for (ref,) in db.execute(
            "SELECT evidence_id FROM evidence_invalidations WHERE case_id = ?", (case_id,),
        )}
    policy = CTBenchReadPolicy(capture_commands(frozen), 37)
    raw = RawOutputStore(db_path.with_name(db_path.name + ".raw_outputs"), case_id)
    relevant = (
        ("1dc0a682b190473b98c6a07262c86104", 13, "Core_SW_01", "display ospf peer", 0, 3908),
        ("d03b0732fdb54cb18c35e54144248b11", 17, "FW_01", "display current-configuration", 0, 4096),
        ("177d24cc5b9f4463a62460e42c5f1f70", 17, "FW_01", "display current-configuration", 4096, 8192),
        ("a9096a1cc4d241a1a4fb9c4eebc1a67e", 17, "FW_01", "display ip routing-table", 0, 4096),
    )

    def events(kind):
        return [row["payload"] for row in trace if row["kind"] == kind]

    def archived_windows(round_number):
        wire = json.loads((run / "sdk" / f"{round_number:04}-request.json").read_text())["body"]["messages"]
        assert wire[0]["content"].startswith("# General Diagnosis Agent")
        return json.loads(wire[-1]["content"])["evidence_working_set"]

    actors, epochs, windows = set(), set(), []
    for identity, turn, device, command, start, end in relevant:
        [wire] = [row for row in archived_windows(turn) if row["receipt_id"] == identity]
        [delivered] = [row for row in events("evidence_window_delivered") if row["receipt_id"] == identity]
        assert delivered["substantive"] and delivered["epoch_match"] == "MATCH" and delivered["stream"] == "stdout"
        assert (delivered["start_byte"], delivered["end_byte"]) == (start, end)
        assert all(wire[key] == delivered[key] for key in (
            "observation_id", "stream", "start_byte", "end_byte", "blob_digest", "slice_digest",
        ))
        assert wire["task_revision"] == task.revision == 0
        assert any(
            row["actor"] == delivered["actor"] and row["invocation"] == delivered["invocation"]
            and identity in row["receipt_ids"] for row in events("evidence_working_set_confirmed")
        )
        assert any(row["invocation"] == delivered["invocation"] for row in events("model_response_acknowledged"))
        observation = observations[wire["observation_id"]]
        assert observation.status == "SUCCEEDED" and observation.device == device.upper()
        assert observation.request is not None and observation.request.command == command
        ReadPermissionPolicy.for_task(task).check(task, observation.request)
        assert f"ev:{observation.observation_id}:raw-cli" not in invalidated
        actors.add(delivered["actor"])
        epochs.add(tuple(delivered[name] for name in ("config_epoch", "state_epoch")))
        assert all(delivered[name] == observation.payload[name] for name in ("config_epoch", "state_epoch"))
        [source] = [ref for ref in observation.raw_output_refs if ref.stream == "stdout"]
        assert policy.admit(platform="ctbench-display", device=device, command=command).admitted
        assert source.digest == wire["blob_digest"]
        capture = raw.read_capture(source.digest, source.captured_bytes, account=lambda _: None)
        # The frozen server reads universal newlines and prepends the CLI prompt;
        # its decodable response is the authorized new fixture input, not GDA's receipt.
        replay = f"<{device}> {command}\n" + (frozen / device / (command.replace(" ", "_") + ".txt")).read_text()
        assert capture == replay.encode()
        window = capture[start:end]
        assert sha256(window).hexdigest() == wire["slice_digest"]
        windows.append(window)

    assert len(actors) == len(epochs) == 1
    assert next(iter(actors)).startswith("diagnosis.general:")
    assert relevant[0][0] not in {row["receipt_id"] for row in archived_windows(17)}
    assert all(token in windows[0] for token in (
        b"interface 10.1.200.2 (Vlanif201)", b"Router ID: 10.1.254.3", b"10.1.200.1", b"State    : Full",
    ))
    assert b"interface Eth-Trunk2" in windows[1] and b"ip address 10.1.200.1 " in windows[1]
    assert b"ospf 1 router-id 10.1.254.3" in windows[2] and b"network 10.1.200.1 " in windows[2]
    assert b"10.1.200.1/32" in windows[3] and b"10.1.254.3/32" in windows[3]
    assert sha256(db_path.read_bytes()).hexdigest() == db_sha
