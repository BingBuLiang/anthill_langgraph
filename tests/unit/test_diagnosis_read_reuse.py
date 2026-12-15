"""Host reuse of exact reads and unique AFI binding from a prefix."""

from anthill.network.selectors import bind_unique_afi, unique_afi_from_prefix
from anthill.network.reads import ReadRequest, ReadScope


def test_unique_afi_from_prefix_is_deterministic() -> None:
    assert unique_afi_from_prefix("192.0.2.0/24") == "ipv4"
    assert unique_afi_from_prefix("192.0.2.1") == "ipv4"
    assert unique_afi_from_prefix("2001:db8::/32") == "ipv6"
    assert unique_afi_from_prefix("not-an-address") is None
    assert unique_afi_from_prefix(None) is None


def test_bind_unique_afi_fills_missing_family_and_does_not_guess_vrf() -> None:
    request = ReadRequest(
        request_id="req",
        case_id="case",
        device="CE",
        operation="READ_BGP_ROUTE",
        scope=ReadScope(vrf=None, afi_safi=None, table="loc_rib"),
        args={"prefix": "2001:db8:1::/48"},
    )
    bound = bind_unique_afi(request)
    assert bound.scope.afi_safi == "ipv6"
    assert bound.scope.vrf is None


def test_bind_unique_afi_does_not_overwrite_declared_family() -> None:
    request = ReadRequest(
        request_id="req",
        case_id="case",
        device="CE",
        operation="READ_BGP_ROUTE",
        scope=ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
        args={"prefix": "2001:db8:1::/48"},
    )
    assert bind_unique_afi(request).scope.afi_safi == "ipv4"



def test_reuse_requires_successful_recent_read(tmp_path):
    from tests.archive_fixture import archive_case
    from datetime import timedelta
    from anthill.host.epochs import ContextEpochs
    from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
    from anthill.network.read_reuse import reusable_observation
    record, *_ = archive_case(SQLiteDomainStore(tmp_path / "reuse.db"))
    row = record()
    epochs = ContextEpochs(config_epoch="cfg", state_epoch="state")
    assert reusable_observation(row.request,[row],epochs,row.collected_at) == row
    assert not reusable_observation(row.request,[row],epochs,row.collected_at + timedelta(hours=1))
    for updates in ({"truncated":True},{"status":"FAILED"},{"exit_code":1},{"raw_archive_status":"FAILED"}):
        assert not reusable_observation(row.request,[row.model_copy(update=updates)],epochs,row.collected_at)
