"""Offline, no shell or provider traffic."""

from hashlib import sha256

import pytest

from anthill.host.bash_receipts import bash_windows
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

    def check(command, stdout, **changes):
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
            return bash_windows(workspace, tx, command, result | changes, facts)

    return workspace, record, check


def test_exact_windows_and_refresh(dynamic):
    workspace, record, check = dynamic
    old = workspace.version
    command = f"cat {PATH}"
    (full,) = check(command, TEXT)
    assert full["observation_id"] == "O1" and full["text"] == TEXT
    (selected,) = check(f"cat -n {PATH} | sed -n '2,2p'", "     2\t two \n")
    assert selected["text"] == " two \n"
    assert (selected["start_byte"], selected["end_byte"]) == (5, 11)
    assert check(f"sed -n '2,2p' {PATH}", " two \n") == [selected]
    assert check(f"grep -n 'two' {PATH}", "2: two \n") == [selected]
    assert not check(f"grep -n 'two' {PATH}", "1: two \n")
    # Same text and digest, different acquisition. No transfer across observations.
    record("O2", command="ip addr", data=TEXT.encode())
    assert not check(command, TEXT, snapshot_id=old)
    assert workspace.version != old
    assert check(command, TEXT)[0]["observation_id"] == "O2"
    record("O3", command="ip addr", data=b"new")
    assert not check(command, "new")
    assert not check(command, TEXT)
    assert check(command, "new")[0]["observation_id"] == "O3"


def test_unverifiable_results_never_grant_coverage(dynamic):
    workspace, _, check = dynamic
    command = f"cat {PATH}"
    for invalid in (
        dict(exit_code=1),
        dict(timed_out=True),
        dict(truncated=True),
        dict(snapshot_id="wrong"),
        dict(status="FAILED"),
        dict(output=TEXT[:-1]),
    ):
        assert not check(command, TEXT, **invalid)
    for other in (
        "cat /workspace/work/ip_addr.txt",
        "cat ../work/ip_addr.txt",
        f"python analysis.py # {PATH}",
        f"cat {PATH} | awk '1'",
        "cat CE/missing.txt",
    ):
        assert not check(other, TEXT)
    for changed in (TEXT.replace("\r", ""), TEXT[:-1], TEXT + "!", "one\r\n two\nlast"):
        assert not check(command, changed)
    dest = workspace.root / PATH
    dest.unlink()
    dest.symlink_to(workspace.base / "private")
    assert not check(command, TEXT)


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
        (window,) = bash_windows(workspace, tx, f"sed -n '2,2p' {PATH}", result, facts)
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
