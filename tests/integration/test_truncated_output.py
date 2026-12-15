"""A partial route response cannot prove absence."""
import pytest
from anthill.network.capabilities import BgpRouteCapability, CoverageCompleteness, ParseStatus, DomainClosure
from anthill.network.frr import READ_BGP_ROUTE
from anthill.network.reads import ReadRequest, ReadScope

PREFIX = "10.10.10.0/24"


def route_request(**updates) -> ReadRequest:
    return ReadRequest(
        **(
            {
                "request_id": "route-1",
                "case_id": "case-1",
                "device": "CE",
                "operation": READ_BGP_ROUTE,
                "scope": ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
                "args": {"prefix": PREFIX},
            }
            | updates
        )
    )


def test_a_partial_empty_payload_cannot_become_an_absence_fact() -> None:
    capability = BgpRouteCapability(
        parser_version="frr-v1",
        semantic_model_version="bgp-route-v1",
        negative_proof=DomainClosure.CLOSED_WORLD,
    )
    payload = {
        "scope": {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "table": "loc_rib",
                  "prefix": PREFIX},
        "selection": "selected",
        "routes": [],
        "completeness": CoverageCompleteness.PARTIAL.value,
    }

    result = capability.interpret_payload(route_request(), payload)

    assert result.status is ParseStatus.INCOMPLETE
    assert result.evidence == ()


@pytest.mark.parametrize(
    "completeness", [CoverageCompleteness.PARTIAL, CoverageCompleteness.UNKNOWN]
)
def test_only_complete_coverage_may_prove_absence(completeness) -> None:
    capability = BgpRouteCapability(
        parser_version="frr-v1",
        semantic_model_version="bgp-route-v1",
        negative_proof=DomainClosure.CLOSED_WORLD,
    )
    payload = {
        "scope": {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "table": "loc_rib",
                  "prefix": PREFIX},
        "selection": "selected",
        "routes": [],
        "completeness": completeness.value,
    }

    assert capability.interpret_payload(route_request(), payload).evidence == ()
