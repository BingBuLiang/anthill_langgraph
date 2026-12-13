"""Old journals are audit artifacts and must never be upgraded in place."""

import sqlite3
from hashlib import sha256

import pytest

from anthill.contracts.errors import ContractViolation
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("version", [16, 19, 20, 21, 22])
def test_archived_pre_runtime_journal_is_rejected_without_rewriting(tmp_path, version):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.execute(f"PRAGMA user_version={version}")
        db.execute("CREATE TABLE diagnostic_archive (payload TEXT)")
        db.execute("INSERT INTO diagnostic_archive VALUES ('historical assessment')")
    before = sha256(path.read_bytes()).digest()
    for read_only in (True, False):
        with pytest.raises(ContractViolation, match="unsupported SQLite schema version"):
            SQLiteDomainStore(path, read_only=read_only)
        assert sha256(path.read_bytes()).digest() == before
