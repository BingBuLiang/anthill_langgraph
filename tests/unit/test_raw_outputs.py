from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

import pytest
from pydantic import ValidationError

from anthill.evidence.observations import RawOutputRef
from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES, RawOutputError, RawOutputStore


def test_atomic_content_deduplication_and_case_isolation(tmp_path) -> None:
    root = tmp_path / "raw"
    store = RawOutputStore(root, "../case/one")
    data = b"\r\n\xff\x1b[0m" * 8000
    expected = sha256(data).hexdigest()

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert set(pool.map(store.put, [data] * 16)) == {expected}

    assert store.digests() == {expected}
    assert list(root.rglob("*.tmp")) == []
    (blob,) = root.rglob(expected)
    assert blob.stat().st_mode & 0o777 == 0o600
    assert blob.read_bytes() == data
    assert store.read_range(expected, len(data), 1, 4).data == data[1:4]
    other = RawOutputStore(root, "case:two")
    with pytest.raises(RawOutputError, match="RAW_OUTPUT_MISSING"):
        other.read_range(expected, len(data), 1, 4)
    assert other.put(data) == expected
    assert len(list(root.rglob(expected))) == 2


def test_missing_corrupt_and_replaced_blob(tmp_path) -> None:
    store = RawOutputStore(tmp_path / "raw", "case")
    data = b"abc"
    digest = store.put(data)
    (blob,) = tmp_path.rglob(digest)
    blob.write_bytes(b"bad")
    with pytest.raises(RawOutputError, match="RAW_OUTPUT_DIGEST_MISMATCH"):
        store.put(data)
    with pytest.raises(RawOutputError, match="RAW_OUTPUT_DIGEST_MISMATCH"):
        store.read_range(digest, 3, 0, 1)
    blob.unlink()
    with pytest.raises(RawOutputError, match="RAW_OUTPUT_MISSING"):
        store.read_range(digest, 3, 0, 1)
    outside = tmp_path / "outside"
    outside.write_bytes(data)
    blob.symlink_to(outside)
    with pytest.raises(RawOutputError, match="RAW_OUTPUT_READ_FAILED"):
        store.read_range(digest, 3, 0, 1)
    blob.unlink()
    shard = blob.parent
    shard.rmdir()
    shard.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(RawOutputError, match="RAW_OUTPUT_WRITE_FAILED"):
        store.put(data)


def test_complete_empty_stream_and_invalid_references(tmp_path) -> None:
    store = RawOutputStore(tmp_path / "raw", "case")
    digest = store.put(b"")
    assert store.read_range(digest, 0, 0, 0).data == b""
    assert RawOutputRef(stream="stdout", digest=digest, captured_bytes=0, capture_complete=True)
    with pytest.raises(ValidationError, match="truncated stream cannot be complete"):
        RawOutputRef(
            stream="stdout", digest=digest, captured_bytes=0,
            capture_complete=True, truncated=True,
        )
    for bad in ("../" + digest, digest.upper(), "/bin/sh", "short"):
        with pytest.raises(RawOutputError, match="RAW_OUTPUT_INVALID_REFERENCE"):
            store.read_range(bad, 0, 0, 0)
    for start, end in ((-1, 0), (1, 0), (0, 1), (True, 0)):
        with pytest.raises(RawOutputError, match="RAW_OUTPUT_INVALID_RANGE"):
            store.read_range(digest, 0, start, end)


def test_line_context_and_multibyte_offsets(tmp_path) -> None:
    store = RawOutputStore(tmp_path / "raw", "case")
    data = b"banner\r\n\n" + "甲乙".encode() + b"\xff\n" + b"x" * (MAX_WINDOW_BYTES + 1)
    n = len(data)
    digest = store.put(data)
    window = store.read_lines(digest, n, 3, before=1, after=1)
    assert window.start_byte == len(b"banner\r\n")
    assert window.end_byte == window.start_byte + MAX_WINDOW_BYTES
    assert window.start_line == 2 and window.scanned_bytes == n
    assert window.text.startswith("\n甲乙\ufffd\n")
    assert store.read_range(digest, n, 10, 11).text == "\ufffd"
    assert len(store.read_lines(digest, n, 4).data) == MAX_WINDOW_BYTES
    with pytest.raises(RawOutputError, match="RAW_OUTPUT_LINE_MISSING"):
        store.read_lines(digest, n, 5)


def test_committed_case_authority_and_legacy_observations(tmp_path) -> None:
    from datetime import UTC, datetime

    from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
    from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
    from anthill.evidence.observations import ObservationStatus
    from anthill.network.reads import ReadRequest
    from anthill.evidence.observations import ObservationRecord

    task = TaskContract(
        question="Where is the route?", goal=DiagnosisGoal.single_symptom("route missing"),
        readable_devices={"CE"}, allowed_operations={"READ_CLI"},
        allowed_config_sections={"bgp"},
    )
    first = CaseRecord(case_id="case:first", task=task)
    second = CaseRecord(case_id="case:second", task=task)
    store = SQLiteDomainStore(tmp_path / "state.sqlite3")
    outputs = store.raw_outputs(first.case_id)
    digest = outputs.put(b"one\n")
    request = ReadRequest(
        case_id=first.case_id, request_id="read-1", device="CE",
        command="show running-config bgpd",
    )
    legacy = {
        "observation_id": "obs:old", "request_id": request.request_id, "case_id": first.case_id,
        "device": request.device, "operation": "READ_CLI",
        "status": ObservationStatus.SUCCEEDED, "payload":{"executed_command":request.command},
        "collected_at": datetime.now(UTC), "request": request,
    }
    observed = ObservationRecord.model_validate(legacy | {
        "observation_id": "obs:new", "raw_archive_status": "AVAILABLE",
        "raw_output_refs": [{
            "stream": "stdout", "digest": digest, "captured_bytes": 4, "capture_complete": True,
        }],
    })
    with store.transaction() as tx:
        tx.create(first)
        tx.create(second)
        tx.append_observation(ObservationRecord.model_validate(legacy))

    with pytest.raises(RuntimeError, match="rollback"), store.transaction() as tx:
        tx.append_observation(observed)
        raise RuntimeError("rollback")
    assert store.orphan_raw_digests(first.case_id) == {digest}
    with pytest.raises(RawOutputError, match="NOT_COMMITTED"):
        store.read_raw_output(first, observed.observation_id, "stdout", line=1)

    with store.transaction() as tx:
        tx.append_observation(observed)
    reopened = SQLiteDomainStore(store.path)
    assert not reopened.orphan_raw_digests(first.case_id)
    window = reopened.read_raw_output(first, observed.observation_id, "stdout", line=1)
    assert window.data == b"one\n"
    with pytest.raises(RawOutputError, match="NOT_COMMITTED"):
        reopened.read_raw_output(second, observed.observation_id, "stdout", line=1)
    with pytest.raises(RawOutputError, match="NOT_COMMITTED"):
        reopened.read_raw_output(first, digest, "stdout", line=1)
    with pytest.raises(RawOutputError, match="RAW_OUTPUT_UNAVAILABLE"):
        reopened.read_raw_output(first, "obs:old", "stdout", line=1)


def test_nonsemantic_structure_and_line_location(tmp_path):
    archive = RawOutputStore(tmp_path / "locations", "case:locations")
    data = b'{"body":{"key":1}}\n'
    digest = archive.put(data)
    captured, start, end = archive.structure_range(digest, len(data), "json_object", 10)
    assert captured[start:end] == b'{"key":1}'
    assert archive.read_lines(digest, len(data), 1).data == data
    with pytest.raises(RawOutputError, match="RAW_OUTPUT_STRUCTURE_KIND_INVALID"):
        archive.structure_range(digest, len(data), "config_block", 10)
