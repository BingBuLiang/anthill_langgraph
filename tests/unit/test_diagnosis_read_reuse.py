"""Host reuse of exact reads and unique AFI binding from a prefix."""

from anthill.host.diagnosis_read import reusable_read_feedback
from anthill.network.selectors import bind_unique_afi, unique_afi_from_prefix
from anthill.contracts.context_pack import ReadFeedback
from anthill.contracts.enums import EvidenceReadStatus, ObservationStatus
from anthill.contracts.network import ReadRequest, ReadScope


def _feedback(**updates: object) -> ReadFeedback:
    request = ReadRequest(
        request_id="req",
        case_id="case",
        device="CE",
        operation="READ_BGP_ROUTE",
        scope=ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
        args={"prefix": "192.0.2.0/24"},
    )
    payload = {
        "request": request,
        "observation_id": "obs-1",
        "status": ObservationStatus.SUCCEEDED,
        "evidence_status": EvidenceReadStatus.ACQUIRED,
        "truncated": False,
        "adapter_calls": 1,
        "physical_reads": 1,
    }
    payload.update(updates)
    return ReadFeedback.model_validate(payload)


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


def test_reusable_read_feedback_requires_success_and_no_refresh() -> None:
    cached = _feedback()
    assert reusable_read_feedback(cached, refresh_reason=None) is cached
    assert reusable_read_feedback(cached, refresh_reason="Need a later sample") is None
    assert reusable_read_feedback(
        _feedback(status=ObservationStatus.TIMED_OUT), refresh_reason=None,
    ) is None
    assert reusable_read_feedback(
        _feedback(evidence_status=EvidenceReadStatus.UNSUPPORTED), refresh_reason=None,
    ) is None
