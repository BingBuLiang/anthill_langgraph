import pytest
from pydantic import ValidationError

from anthill.evidence.observations import ContextEpochs
from anthill.network.tools import CliReadProposal
from anthill.evidence.read_reuse import reusable_observation

READ = {
    "device": "CE",
    "command":"show running-config bgpd",
    "purpose": "Inspect the import binding associated with the reported route.",
}


def test_action_schema_separates_read_and_lifecycle() -> None:
    turn = CliReadProposal.model_validate(READ)
    assert turn.command == READ["command"]
    with pytest.raises(ValidationError):
        CliReadProposal.model_validate({})
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        CliReadProposal.model_validate(READ | {"reason": "Stop."})
    for field in ("case_id", "request_id", "initiator", "observation_id", "config_epoch"):
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            CliReadProposal.model_validate(READ | {field: "forged"})


def test_read_deduplication_is_query_and_version_bound(tmp_path):
    from tests.archive_fixture import archive_case
    from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
    record, *_ = archive_case(SQLiteDomainStore(tmp_path / "query.db"))
    row = record()
    first = ContextEpochs(config_epoch="cfg", state_epoch="state")
    def reuse(req, epochs=first):
        return reusable_observation(req,[row],epochs,row.collected_at)
    assert reuse(row.request.model_copy(update={"request_id":"retry"})) == row
    assert not reuse(row.request.model_copy(update={"command":"show running-config"}))
    assert not reuse(row.request, ContextEpochs(config_epoch="new",state_epoch="state"))
    assert not reuse(row.request, ContextEpochs(config_epoch="cfg"))
