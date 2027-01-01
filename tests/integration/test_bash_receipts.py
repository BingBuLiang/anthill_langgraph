"""Offline, no shell or provider traffic."""

import json
from hashlib import sha256

import pytest

from anthill.evidence.raw_outputs import RawOutputError
from anthill.host.bash_receipts import bash_windows
from anthill.host.knowledge_files import KnowledgeFiles
from anthill.host.workspace import Workspace
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from tests.archive_fixture import archive_case

CASE = "case:receipts"
PATH = "CE/ip_addr.txt"
TEXT = "one\r\n two \nlast"


@pytest.fixture
def dynamic(tmp_path):
    store = SQLiteDomainStore(tmp_path / "case.db")
    record, _, _, _, _ = archive_case(store, CASE)
    record(command="ip addr", data=TEXT.encode())
    workspace = Workspace(CASE, tmp_path / "view")
    with store.transaction() as tx:
        workspace.sync(tx)

    def check(stdout, paths=(PATH,), **changes):
        result = dict(
            status="COMPLETED",
            exit_code=0,
            truncated=False,
            timed_out=False,
            snapshot_id=workspace.version,
            output=stdout,
        )
        facts = dict(stdout=sha256(stdout.encode()).hexdigest(), stderr=sha256(b"").hexdigest())
        with store.transaction() as tx:
            return bash_windows(workspace, tx, result | changes, dict(facts, accessed=list(paths)))

    return workspace, record, check


def test_exact_windows_and_refresh(dynamic):
    workspace, record, check = dynamic
    old = workspace.version
    (full,) = check(TEXT)
    assert full["observation_id"] == "O1" and full["text"] == TEXT
    (selected,) = check("     2\t two \n")
    assert selected["text"] == " two \n"
    assert (selected["start_byte"], selected["end_byte"]) == (5, 11)
    assert check(" two \n") == [selected]
    assert check("2: two \n") == [selected]
    assert not check("1: two \n")
    # Same text and digest, different acquisition. No transfer across observations.
    record("O2", command="ip addr", data=TEXT.encode())
    assert not check(TEXT, snapshot_id=old)
    assert workspace.version != old
    assert check(TEXT)[0]["observation_id"] == "O2"
    record("O3", command="ip addr", data=b"new")
    assert not check("new")
    assert not check(TEXT)
    assert check("new")[0]["observation_id"] == "O3"


def test_unverifiable_results_never_grant_coverage(dynamic):
    workspace, _, check = dynamic
    for invalid in (
        dict(exit_code=1),
        dict(timed_out=True),
        dict(truncated=True),
        dict(snapshot_id="wrong"),
        dict(status="FAILED"),
        dict(output=TEXT[:-1]),
    ):
        assert not check(TEXT, **invalid)
    for paths in ([], ["../work/private"], ["CE/missing.txt"], ["/etc/passwd"]):
        assert not check(TEXT, paths)
    assert not check("derived result")
    # Unchanged, complete lines in mixed output remain eligible. No edited
    # line may be reconstructed from the file to fill a gap in model input.
    for changed, missing in (
        (TEXT.replace("\r", ""), "one"),
        (TEXT[:-1], "last"),
        (TEXT + "!", "last"),
        ("one\r\n two\nlast", " two "),
    ):
        assert not any(missing in w["text"] for w in check(changed))
    dest = workspace.root / PATH
    dest.unlink()
    dest.symlink_to(workspace.base / "private")
    assert not check(TEXT)


@pytest.mark.asyncio
async def test_receipts_bind_delivered_bytes_to_one_acquisition(tmp_path):
    from anthill.host.grounding import received_content

    store = SQLiteDomainStore(tmp_path / "receipt.db")
    record, call, _, actor, _ = archive_case(store, CASE)
    record(command="ip addr", data=TEXT.encode())
    workspace = Workspace(CASE, tmp_path / "view")
    stdout = " two \n"
    with store.transaction() as tx:
        workspace.sync(tx)
        result = dict(
            status="COMPLETED",
            exit_code=0,
            truncated=False,
            timed_out=False,
            snapshot_id=workspace.version,
            output=stdout,
        )
        facts = dict(stdout=sha256(stdout.encode()).hexdigest(), stderr=sha256(b"").hexdigest())
        (window,) = bash_windows(workspace, tx, result, dict(facts, accessed=[PATH]))
    ref = window["material_ref"]
    args = dict(observation_id="O1", line_ranges=[[2, 2], [1, 2]])
    await call("record_evidence", **args)
    with store.transaction(write=False) as tx:
        assert tx.span(CASE, "E1")
        assert not received_content(tx, CASE, actor)("E1")
    projection = dict(
        material_refs=[ref],
        evidence_bodies=[window],
        feedback=[],
        source_revision=dict(presentation=dict(resident=[["O1", "stdout", 5, 11, ref]])),
    )
    await call("record_evidence", presented=dict(events=[], projection=projection), **args)
    record("O2", command="ip addr", data=TEXT.encode())
    await call("record_evidence", observation_id="O2", line_ranges=[[2, 2]])
    with store.transaction(write=False) as tx:
        check = received_content(tx, CASE, actor)
        assert check("E1")
        assert not check("E2")
        assert tx.span(CASE, "E3").observation_id == "O2"
        assert not check("E3")


def test_mixed_displays_need_unambiguous_source_and_exact_positions(dynamic):
    workspace, record, check = dynamic
    record("O2", command="show ip", data=b"one\r\n two \nother")
    paths = [PATH, "CE/show_ip.txt"]
    assert not check(TEXT, paths)  # refreshed between Bash and delivery
    assert not check("one\r\n two \n", paths)
    assert not check("2: two \n", paths)
    assert not check("     1\tone\r\n     2\t two \n", paths)
    (window,) = check("labels\n1:one\r\n2- two \n3-last", paths)
    assert window["text"] == TEXT and window["observation_id"] == "O1"
    assert check("     1\tone\r\n     2\t two \n     3\tlast=== next ===\n", paths) == [window]
    record("O3", command="test", data=TEXT.encode())
    with_duplicate = paths + ["CE/test.txt"]
    assert not check(TEXT, with_duplicate)  # O3 changed the snapshot
    assert not check(TEXT, with_duplicate)  # still ambiguous on the new snapshot
    assert check(TEXT, ["CE/test.txt"])[0]["observation_id"] == "O3"


def test_filename_and_original_line_must_agree(dynamic):
    _, record, check = dynamic
    (expected,) = check("2: two \n")
    assert check(f"{PATH}:2: two \n") == [expected]
    assert check(f"./{PATH}-2- two \n") == [expected]
    assert not check(f"{PATH}:1: two \n")
    assert not check(f"{PATH}:2: two\n")
    assert not check(f"{PATH}:2: two \n", truncated=True)
    assert not check("CE/unread.txt:2: two \n")
    record("O2", command="show ip", data=b"other\n two \n")
    paths = [PATH, "CE/show_ip.txt"]
    assert not check(f"{PATH}:2: two \n", paths)  # changed snapshot
    assert not check(f"{PATH}:2: two \n", paths)  # ambiguous even with a label
    assert not check("CE/show_ip.txt:1:one\r\n", paths)
    assert not check(f"{PATH}:1:one\r\n", ["CE/show_ip.txt"])


def test_slice_then_number_does_not_credit_coincidental_lines(dynamic):
    _, record, check = dynamic
    record("O2", command="ip addr", data=b"header\n#\nstart\n#\nend\n")
    assert not check("start\n")  # changed snapshot
    assert not check("     1\tstart\n     2\t#\n     3\tend\n")
    (window,) = check("     3\tstart\n     4\t#\n     5\tend\n")
    assert window["text"] == "start\n#\nend\n"
    assert window["start_byte"] == len(b"header\n#\n")


@pytest.mark.asyncio
async def test_missing_spans_identify_only_authorized_sources(tmp_path, monkeypatch):
    from anthill.contracts.references import ReferenceIssue
    from anthill.evidence.sources import validation_sources
    from anthill.host.grounding import received_content, require_content

    store = SQLiteDomainStore(tmp_path / "missing.db")
    record, call, _, actor, _ = archive_case(store, CASE)
    record(command="ip addr", data=b"private first\nprivate second\n")
    await call("record_evidence", observation_id="O1", line_ranges=[[1, 1], [2, 2]])
    with store.transaction(write=False) as tx:
        received = received_content(tx, CASE, actor)
        lookup = validation_sources(tx, CASE)
        with pytest.raises(ReferenceIssue) as rejected:
            require_content(received, ["E1", "E2", "E1"], "sources", lookup=lookup)
        error = rejected.value
        assert error.code == "EVIDENCE_CONTENT_REQUIRED" and error.field == "sources"
        assert "Missing: E1, E2." in error.guidance
        assert error.guidance.count("E1 (O1, CE, ip addr, stdout lines 1-1)") == 1
        assert "E2 (O1, CE, ip addr, stdout lines 2-2)" in error.guidance
        assert "private" not in error.guidance and "read_evidence" in error.guidance
        assert not received("E1") and not received("E2")
        with pytest.raises(ReferenceIssue) as unknown:
            require_content(received, ["E99"], "sources", lookup=lookup)
        assert "ip addr" not in unknown.value.guidance

        monkeypatch.setattr("anthill.evidence.sources.authorized_source", lambda *_: False)
        with pytest.raises(ReferenceIssue) as denied:
            require_content(received, ["E1"], "sources", lookup=validation_sources(tx, CASE))
        assert "ip addr" not in denied.value.guidance and "O1" not in denied.value.guidance


def test_filename_prefix_cannot_turn_literal_text_into_a_numbered_match(dynamic):
    _, record, check = dynamic
    record("O2", command="ip addr", data=b"first\n2:literal\n3:other\n")
    assert not check("first\n")  # refresh
    assert not check(f"{PATH}:2:literal\n")
    assert not check(f"{PATH}:3:other\n")
    assert check(f"{PATH}:2:2:literal\n")[0]["text"] == "2:literal\n"


async def test_evidence_receipts_are_bound_to_content_and_snapshot(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "case.db")
    record, call, *_ = archive_case(store, CASE)
    record(command="ip addr", data=TEXT.encode())
    await call("record_evidence", observation_id="O1", line_ranges=[[1, 3]])
    workspace = Workspace(CASE, tmp_path / "view")
    files = KnowledgeFiles(workspace)
    path = workspace.base / "evidence/evidence.json"

    def publish():
        with store.transaction() as tx:
            files.refresh_evidence(tx)
        return path.read_bytes()

    def check(output, data, *, truncated=False, exit_code=0, **facts):
        result = dict(
            status="COMPLETED", exit_code=exit_code, output=output, truncated=truncated,
            timed_out=False, snapshot_id=workspace.version,
        )
        defaults = dict(
            stdout=sha256(output.encode()).hexdigest(), stderr=sha256(b"").hexdigest(),
            accessed=["/workspace/evidence/evidence.json"], evidence_digest=sha256(data).hexdigest(),
        )
        with store.transaction() as tx:
            return bash_windows(workspace, tx, result, defaults | facts)

    data = publish()
    row = data.split(b"\n")[1].decode()
    (body,) = check(row, data)
    assert body["material_ref"] == "E1" and body["text"] == TEXT
    assert check(TEXT + "\n", data) == [body]
    labelled = "===== E1\n" + TEXT + "\n"
    assert check(labelled, data) == [body]
    assert not check(labelled, data, exit_code=1)
    assert not check(labelled, data, truncated=True)
    assert not check(labelled, data, evidence_digest="stale")
    assert not check(row, data, accessed=[])
    assert not check(row, data, truncated=True)
    assert not check(row, data, stderr="error")
    assert not check(row, data, evidence_digest="stale")
    assert not check(row[:-1], data)
    assert not check(row.replace("O1", "O2"), data)
    assert not check(TEXT.replace("\r", ""), data)
    assert not check(path.with_name("evidence_index.json").read_text(), data)

    record("O2", command="ip addr", data=TEXT.encode())
    assert not check(row, data)
    await call("record_evidence", observation_id="O2", line_ranges=[[1, 3]])
    new = publish()
    assert not check(TEXT, new)
    assert not check(labelled, new)
    assert not check(row, new)
    assert [b["material_ref"] for b in check(new.decode(), new)] == ["E1", "E2"]

    def unavailable(*args, **kwargs):
        raise RawOutputError("RAW_OUTPUT_MISSING")

    monkeypatch.setattr(type(store.raw_outputs(CASE)), "read_capture", unavailable)
    assert not check(new.decode(), new)
    assert all(row["text"] is None for row in json.loads(publish())["evidence"].values())


def test_q81_labelled_evidence_is_byte_exact_and_unambiguous():
    from pathlib import Path

    from anthill.host.bash_receipts import _labelled_records

    # A4 dsh.jsonl lines 4115, 4227 and 4459, individual blocks with original CRLF.
    data = json.loads((Path(__file__).parents[1] / "fixtures/q81/evidence.json").read_text())
    entries = {r["ref"]: r for r in data.values()}
    for row in data.values():
        output = row["output"].encode()
        assert _labelled_records(output, entries) == {row["ref"]}
        assert not _labelled_records(output.replace(b"\r", b""), entries)
        assert not _labelled_records(output.replace(row["ref"].encode(), b"E999"), entries)
        assert not _labelled_records(output + b"extra", entries)
        assert not _labelled_records(output, dict(entries, E999=row))
    batch = (data["4227"]["output"] + data["4459"]["output"]).encode()
    assert _labelled_records(batch, entries) == {"E204", "E232"}
    assert _labelled_records(batch[:-30], entries) == {"E204"}
