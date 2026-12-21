"""Offline regression through the same journal, tool dispatcher and SQLite archive."""

from anthill.host.history import delivery_receipt
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from tests.archive_fixture import archive_case, capacity_candidate


async def test_exact_anchor_reused_across_restart(tmp_path):
    path = tmp_path / "capture.db"
    store = SQLiteDomainStore(path)
    record, call, context, actor, hooks = archive_case(store)
    row = record("O1", b"first\nsecond\nthird\n")
    first = (await call("record_evidence", observation_id="O1", line_ranges=[[2, 2]]))["result"]
    assert context()["projection"]["evidence_bodies"][0]["text"] == "second\n"
    assert first["evidence_refs"][0] == "E1"
    with SQLiteDomainStore(path).transaction(write=False) as tx:
        assert tx.observation(row.case_id, "O1") == row
        assert tx.span(row.case_id, "E1").start_byte == 6
        assert hooks["resolve"](tx, row.case_id, actor, "E1") == "E1"
        assert not delivery_receipt(tx, row.case_id, actor, "E1")
    same = (await call("record_evidence", presented=context(), observation_id="O1", line_ranges=[[2, 2]]))["result"]
    assert same["evidence_refs"][0] == "E1"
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
    assert first["next_page"] is None and first["search_complete"]
    [hit] = first["match_locations"]
    assert hit["restore"]["observation_id"] == "O2" and hit["match_range"] == [4, 10]
    with store.transaction(write=False) as tx:
        assert not tx.spans(row.case_id)


async def test_historical_inspection_is_not_a_current_grant(tmp_path):
    store = SQLiteDomainStore(tmp_path / "history.db")
    record, call, context, actor, hooks = archive_case(store)
    row = record(data=b"old config")
    await call("record_evidence", observation_id="O1", line_ranges=[[1, 1]])
    await call("query_topology")
    # A referenceable locator alone cannot confirm a read.
    with store.transaction(write=False) as tx:
        folded = context()
        folded["projection"] = capacity_candidate(
            tx, row.case_id, actor, hooks["project"], folded["projection"], [("O1", 0, 10)],
        )
    assert "old config" not in str(folded)
    assert (await call("inspect_evidence", ref="E1", presented=folded))["result"]["text"] == "old config"
    with store.transaction(write=False) as tx:
        assert hooks["resolve"](tx, row.case_id, actor, "E1") == "E1"
        assert not delivery_receipt(tx, row.case_id, actor, "E1")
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


def test_span_provenance_filters_and_archive_integrity(tmp_path):
    import pytest

    from anthill.contracts.errors import ContractViolation
    from anthill.evidence.pool import EvidenceSpan, register_span
    from anthill.network.reads import ReadRequest
    from tests.fixtures.config_evidence import SAMPLE_CONFIG, archived_config

    path = tmp_path / "pool.db"
    store = SQLiteDomainStore(path)
    case = "case:metadata"
    archive_case(store, case)
    req = ReadRequest(case_id=case, request_id="config", device="CE", command="show running-config")
    source = archived_config(store.raw_outputs(case), req, initiator="GDA", executor="adapter", task_ref="task")
    with store.transaction() as tx:
        row = tx.register_observation(source)
        raw, = row.raw_output_refs
        whole = register_span(tx, case, "O1", raw, 0, SAMPLE_CONFIG)
        part = register_span(tx, case, "O1", raw, 0, SAMPLE_CONFIG[:9])
        assert whole.origin == "EXPLICIT_CONFIG" and whole.coverage.completeness == "COMPLETE"
        assert whole.coverage.negative_proof == part.coverage.negative_proof == "OPEN_WORLD"
        assert part.coverage.completeness == "PARTIAL" and part.capture_complete
        assert part.captured_bytes == len(SAMPLE_CONFIG)
        assert (part.initiator, part.executor, part.task_ref) == ("GDA", "adapter", "task")
        assert part.version == whole.version == row.version
        assert set(whole.model_dump()) == set(
            "span_id observation_id device command origin stream start_byte end_byte blob_digest "
            "slice_digest captured_bytes capture_complete truncated coverage version initiator "
            "executor task_ref".split()
        )
        assert EvidenceSpan.model_validate_json(whole.model_dump_json()) == whole
        for change in ({"device": "fake"}, {"coverage": whole.coverage}, {"slice_digest": "f"*64},
                       {"version": part.version.model_copy(update={"config_epoch": "future"})}):
            with pytest.raises(ContractViolation, match="INTEGRITY"):
                tx.retain_span(case, part.model_copy(update={"span_id": "E3", **change}))
    with SQLiteDomainStore(path).transaction(write=False) as tx:
        assert tx.span(case, "E1") == whole
        assert tx.spans(case, device="CE", command=req.command) == (part, whole)
        assert tx.spans(case, limit=-1) == (part, whole)
        assert not tx.spans(case, device="other") and not tx.spans(case, command="show")
        assert set(tx.observation_spans(case, "O1")) == {whole, part}
    blob, = tmp_path.glob(f"*.raw_outputs/*/sha256/*/{raw.digest}")
    blob.write_bytes(b"x" * len(SAMPLE_CONFIG))
    for start, end in ((1, 4), (0, 9)):
        with store.transaction() as tx, pytest.raises(ContractViolation, match="DIGEST_MISMATCH"):
            register_span(tx, case, "O1", raw, start, SAMPLE_CONFIG[start:end])


def test_unclassified_truncated_and_ineligible_sources(tmp_path):
    import pytest

    from anthill.contracts.errors import ContractViolation
    from anthill.evidence.pool import register_span

    store = SQLiteDomainStore(tmp_path / "admission.db")
    record, *_ = archive_case(store)
    row = record("O1", b"partial", truncated=True)
    case = row.case_id
    with store.transaction() as tx:
        raw, = row.raw_output_refs
        part = register_span(tx, case, "O1", raw, 0, b"partial")
        assert part.origin == "UNKNOWN" and part.truncated and part.capture_complete is False
        assert part.coverage.completeness == "PARTIAL" and part.coverage.negative_proof == "OPEN_WORLD"
        for oid, status in (("O2", "COMMAND_ERROR"), ("O3", "EMPTY_OUTPUT")):
            tx.append_observation(row.model_copy(update={
                "observation_id": oid, "payload": {**row.payload, "cli_status": status}
            }))
            with pytest.raises(ContractViolation, match="EVIDENCE_SPAN_INVALID"):
                register_span(tx, case, oid, raw, 0, b"partial")
        assert tx.spans(case) == (part,)


async def test_global_lines_and_explicit_large_selection(tmp_path):
    store = SQLiteDomainStore(tmp_path / "lines.db")
    record, call, context, *_ = archive_case(store)
    middle = "接口\r\n" + "x" * 9000 + "\n"
    row = record("O1", ("头\n" + middle + "tail").encode())
    window = await call(lines=[2, 2])
    with store.transaction(write=False) as tx:
        assert not tx.spans(row.case_id)
    for bad in ([0, 1], [4, 3], [4, 5], [True, 2]):
        result = await call("record_evidence", observation_id="O1", line_ranges=[bad])
        assert result["outcome"] == "REJECTED"
    result = await call("record_evidence", observation_id="O1", line_ranges=[[2, 3]])
    view = context()["projection"]
    [body] = view["evidence_bodies"]
    assert "E1" in view["material_refs"]
    assert body["byte_range"] == [window["result"]["end_byte"], 4 + len(middle.encode())]
    assert window["result"]["text"] + body["text"] == middle
    assert window["result"]["text"].encode() == middle.encode()[:window["result"]["end_byte"] - 4]
    restored = await call("inspect_evidence", ref="E1")
    assert restored["result"]["text"] == middle
    with store.transaction(write=False) as tx:
        assert len(tx.spans(row.case_id)) == 1
        assert not any(e["kind"] == "cognition_committed" for e in tx.diagnosis_events(row.case_id))


async def test_exact_identity_across_sources_search_and_failed_batch(tmp_path):
    from anthill.host.budget import BudgetResource

    store = SQLiteDomainStore(tmp_path / "identity.db")
    record, call, context, *_ = archive_case(store, quotas={BudgetResource.MODEL_RAW_BYTES: 8})
    first = record("O1", b"x\nx\ny\n", truncated=True)
    record("O2", b"x\nx\ny\n")
    selection = {"line_ranges": [[1, 1], [2, 2], [1, 1]]}
    result = await call("record_evidence", observation_id="O1", **selection)
    assert result["result"]["evidence_refs"] == ["E1", "E2"]
    assert all(r["truncated"] and r["coverage"] == "PARTIAL"
               for r in context()["projection"]["evidence_index"])
    other = await call("record_evidence", observation_id="O2", **selection)
    assert other["result"]["evidence_refs"] == ["E3", "E4"]
    repeated = await call("record_evidence", observation_id="O1", **selection)
    assert result["result"]["status"] == "RECORDED"
    assert repeated["result"] == {
        **result["result"], "status": "UNCHANGED",
        "message": "These spans already exist. No new evidence was created.",
    }
    denied = await call("record_evidence", observation_id="O2", line_ranges=[[3, 3], [1, 3]])
    assert denied["reason_code"] == "BUDGET_EXHAUSTED"
    matches = await call("search_evidence", observation_id="O2", device="CE")
    assert [m["ref"] for m in matches["result"]["matches"]] == ["E3", "E4"]
    with store.transaction(write=False) as tx:
        assert len(tx.spans(first.case_id)) == 4
        assert len({s.slice_digest for s in tx.spans(first.case_id)}) == 1
