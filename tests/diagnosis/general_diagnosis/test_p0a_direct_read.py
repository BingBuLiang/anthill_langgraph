import pytest
from pydantic import ValidationError

from anthill.host.epochs import ContextEpochs
from anthill.network.tools import DiagnosisReadProposal
from anthill.network.read_reuse import reusable_observation

READ = {
    "device": "CE",
    "operation": "READ_DEVICE_CONFIG",
    "args": {"section": "bgp"},
    "purpose": "Inspect the import binding associated with the reported route.",
}


def test_action_schema_separates_read_and_lifecycle() -> None:
    turn = DiagnosisReadProposal.model_validate(READ)
    assert turn.operation == "READ_DEVICE_CONFIG"
    with pytest.raises(ValidationError):
        DiagnosisReadProposal.model_validate({})
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        DiagnosisReadProposal.model_validate(READ | {"reason": "Stop."})
    for field in ("case_id", "request_id", "initiator", "observation_id", "config_epoch"):
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            DiagnosisReadProposal.model_validate(READ | {field: "forged"})


def test_read_deduplication_is_query_and_version_bound(tmp_path):
    from tests.archive_fixture import archive_case
    from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
    record, *_ = archive_case(SQLiteDomainStore(tmp_path / "query.db"))
    row = record()
    first = ContextEpochs(config_epoch="cfg", state_epoch="state")
    def reuse(req, epochs=first):
        return reusable_observation(req,[row],epochs,row.collected_at)
    assert reuse(row.request.model_copy(update={"request_id":"retry"})) == row
    assert not reuse(row.request.model_copy(update={"args":{"section":"all"}}))
    assert not reuse(row.request, ContextEpochs(config_epoch="new",state_epoch="state"))
    assert not reuse(row.request, ContextEpochs(config_epoch="cfg"))
