import pytest

from anthill.evidence.epochs import ContextEpochs
from anthill.contracts.errors import ContractViolation
from anthill.network.reads import ReadRequest, ReadScope
from anthill.network.capabilities import (
    READ_BGP_ROUTE,
    containerlab_capabilities,
)

_CASE = "case:pack"
_EPOCHS = ContextEpochs(config_epoch="config:2", state_epoch="state:2")


@pytest.mark.parametrize(("table", "peer", "semantics", "valid"), [
    ("loc_rib", None, "exact_prefix", True),
    ("loc-rib", None, "exact_prefix", True),
    ("loc_rib", "192.0.2.1", "exact_prefix", False),
    ("adj_rib_out", None, "exact_prefix", False),
    ("adj_rib_out", "192.0.2.1", "exact_prefix", True),
    ("adj_rib_in_pre_policy", "192.0.2.1", "full_table", False),
])
def test_bgp_request_validation_rejects_illegal_view_combinations(
    table, peer, semantics, valid
) -> None:
    capability = containerlab_capabilities().get(READ_BGP_ROUTE)
    args = {"prefix": "192.0.2.0/24", "semantics": semantics}
    if peer is not None:
        args["peer"] = peer
    scope = {"vrf": "default", "afi_safi": "ipv4", "table": table}
    request = ReadRequest(
        request_id="r", case_id="c", device="CE", operation=READ_BGP_ROUTE,
        scope=ReadScope(**scope), args=args,
    )
    if valid:
        capability.validate_request(request)
    else:
        with pytest.raises(ContractViolation):
            capability.validate_request(request)
