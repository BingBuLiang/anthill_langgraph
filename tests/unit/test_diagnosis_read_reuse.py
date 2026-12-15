def test_reuse_requires_successful_recent_read(tmp_path):
    from tests.archive_fixture import archive_case
    from datetime import timedelta
    from anthill.evidence.observations import ContextEpochs
    from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
    from anthill.evidence.read_reuse import reusable_observation
    record, *_ = archive_case(SQLiteDomainStore(tmp_path / "reuse.db"))
    row = record()
    epochs = ContextEpochs(config_epoch="cfg", state_epoch="state")
    assert reusable_observation(row.request,[row],epochs,row.collected_at) == row
    assert not reusable_observation(row.request,[row],epochs,row.collected_at + timedelta(hours=1))
    for updates in ({"truncated":True},{"status":"FAILED"},{"exit_code":1},{"raw_archive_status":"FAILED"}):
        assert not reusable_observation(row.request,[row.model_copy(update=updates)],epochs,row.collected_at)
