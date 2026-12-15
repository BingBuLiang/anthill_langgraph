"""Collection time describes a sample. Version changes do not overwrite it."""

from datetime import timedelta

import pytest
from tests.archive_fixture import archive_case
from pydantic import ValidationError

from anthill.evidence.observations import ObservationRecord
from anthill.evidence.observations import ContextEpochs
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def test_collection_window_and_version_scope(tmp_path):
    record, *_ = archive_case(SQLiteDomainStore(tmp_path / "versions.db"))
    row = record()
    fields = row.model_dump()
    fields.update(
        collection_started_at=row.collected_at,
        collection_ended_at=row.collected_at - timedelta(seconds=1),
    )
    with pytest.raises(ValidationError):
        ObservationRecord.model_validate(fields)
    fields.update(
        collection_started_at=row.collected_at - timedelta(seconds=2),
        collection_ended_at=row.collected_at,
    )
    anchor = ObservationRecord.model_validate(fields).version
    assert anchor.observed_at == anchor.collection_ended_at == row.collected_at
    assert anchor.collection_started_at == fields["collection_started_at"]
    assert anchor.version_scope == "device:CE"
    assert row.matches_epochs(ContextEpochs(config_epoch="cfg", state_epoch="state"))
    for cfg, state in [
        (None, None),
        ("cfg", None),
        (None, "state"),
        ("new", "state"),
        ("cfg", "new"),
    ]:
        assert not row.matches_epochs(ContextEpochs(config_epoch=cfg, state_epoch=state))
    assert not record("O2", epoch=None).matches_epochs(ContextEpochs(state_epoch="state"))
