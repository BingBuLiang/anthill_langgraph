import pytest

from anthill.contracts.errors import ContractViolation
from anthill.evidence.pool import register_span
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from tests.archive_fixture import archive_case


def test_registration_requires_authenticated_complete_lines(tmp_path):
    store = SQLiteDomainStore(tmp_path / "lines.db")
    record, *_ = archive_case(store)
    source = record("O1", b"first\r\nsecond\nlast")
    raw = source.raw_output_refs[0]
    with store.transaction() as tx:
        first = register_span(tx, source.case_id, "O1", raw, 0, b"first\r\n")
        assert register_span(tx, source.case_id, "O1", raw, 0, b"first\r\n") == first
        register_span(tx, source.case_id, "O1", raw, 14, b"last")
        with pytest.raises(ContractViolation, match="LINE_BOUNDARY"):
            register_span(tx, source.case_id, "O1", raw, 1, b"irst\r\n")
        with pytest.raises(ContractViolation, match="LINE_BOUNDARY"):
            register_span(tx, source.case_id, "O1", raw, 0, b"first")
        with pytest.raises(ContractViolation, match="INTEGRITY"):
            register_span(tx, source.case_id, "O1", raw, 0, b"wrong\r\n")
