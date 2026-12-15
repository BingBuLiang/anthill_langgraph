"""Offline regression through the same journal, tool dispatcher and SQLite archive."""

from anthill.context.projection import fold_for_capacity
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from tests.archive_fixture import archive_case


async def test_exact_anchor_reused_across_restart(tmp_path):
    path = tmp_path / "capture.db"
    store = SQLiteDomainStore(path)
    record, call, context, actor, hooks = archive_case(store)
    row = record("O1", b"first\nsecond\nthird\n")
    first = (await call(observation="O1", lines=[2, 2]))["result"]
    assert first["text"] == "second\n"
    assert first["material_ref"] == "E1"
    with SQLiteDomainStore(path).transaction(write=False) as tx:
        assert tx.observation(row.case_id, "O1") == row
        assert tx.span(row.case_id, "E1").start_byte == 6
        assert hooks["resolve"](tx, row.case_id, actor, "E1") is None
    same = (await call(presented=context(), observation="O1", byte_range=[6, 13]))["result"]
    assert same["material_ref"] == "E1"
    with store.transaction(write=False) as tx:
        assert len(tx.spans(row.case_id)) == 1
        assert hooks["resolve"](tx, row.case_id, actor, "E1") == "E1"


async def test_search_does_not_register_evidence(tmp_path):
    store = SQLiteDomainStore(tmp_path / "search.db")
    record, call, *_ = archive_case(store)
    row = record("O1", b"not here")
    record("O2", b"one needle")
    query = dict(observations=["O1", "O2"], query="needle")
    first = (await call("search_observations", **query))["result"]
    assert not first["match_locations"]
    second = (await call("search_observations", cursor=first["next_cursor"], **query))["result"]
    assert second["observation_id"] == "O2" and second["match_locations"]
    with store.transaction(write=False) as tx:
        assert not tx.spans(row.case_id)


async def test_historical_inspection_is_not_a_current_grant(tmp_path):
    store = SQLiteDomainStore(tmp_path / "history.db")
    record, call, context, actor, hooks = archive_case(store)
    row = record(data=b"old config")
    await call()
    assert (await call("inspect_evidence", ref="E1"))["outcome"] == "REJECTED"
    # A locator-only wire still cannot turn an unconfirmed read into a grant.
    with store.transaction(write=False) as tx:
        folded = fold_for_capacity(tx, row.case_id, actor, context(), hooks["project"])
    assert "old config" not in str(folded)
    assert (await call("inspect_evidence", ref="E1", presented=folded))["outcome"] == "REJECTED"
    await call(byte_range=[0, 10])
    result = await call("inspect_evidence", presented=context(), ref="E1")
    assert result["result"]["status"] == "CURRENT"
    with store.transaction() as tx:
        tx.record(row.case_id, kind="runtime_epochs", config_epoch="new", state_epoch="state")
    result = await call("inspect_evidence", ref="E1")
    assert result["result"]["status"] == "HISTORICAL_ONLY"
    wire = context()["projection"]
    assert "old config" in wire["native_history"][-1]["content"]
    assert not wire["material_refs"]
    with store.transaction(write=False) as tx:
        assert hooks["resolve"](tx, row.case_id, actor, "E1") is None
        assert tx.observation(row.case_id, "O1") == row


def test_acquisition_retry_and_slice_integrity_after_restart(tmp_path):
    import pytest

    from anthill.contracts.errors import ContractViolation
    from anthill.evidence.pool import register_span

    path = tmp_path / "retry.db"
    record, *_ = archive_case(SQLiteDomainStore(path))
    first = record("adapter-a", b"abcdefgh", committed=False)
    second = record("adapter-b", b"abcdefgh", committed=False)
    case = first.case_id
    (raw,) = first.raw_output_refs
    with SQLiteDomainStore(path).transaction() as tx:
        row = tx.register_observation(first)
        assert row.observation_id == "O1"
        with pytest.raises(ContractViolation, match="INTEGRITY"):
            register_span(tx, case, "O1", raw, 1, b"wrong")
        one = register_span(tx, case, "O1", raw, 1, b"bcde")
    with SQLiteDomainStore(path).transaction() as tx:
        assert tx.register_observation(first) == row
        assert tx.register_observation(second).observation_id == "O2"
        assert register_span(tx, case, "O1", raw, 1, b"bcde") == one
        two = register_span(tx, case, "O1", raw, 2, b"cde")
        three = register_span(tx, case, "O2", raw, 2, b"cde")
        assert one.overlaps(two) and not two.overlaps(three)
        assert [one.span_id, two.span_id, three.span_id] == ["E1", "E2", "E3"]
