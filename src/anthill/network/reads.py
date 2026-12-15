from typing import Any, Literal

from pydantic import Field

from anthill.contracts.base import StrictModel

READ_CLI = "READ_CLI"
STATIC_REPLAY_CONFIGURATION = "static_replay_configuration"
BGP_PRE_POLICY_TABLE = "adj_rib_in_pre_policy"


def bgp_route_selection(table: str) -> Literal["selected", "any"]:
    """Map the route view to the selection semantics supported by its evidence."""
    return "any" if table == BGP_PRE_POLICY_TABLE else "selected"


class ReadScope(StrictModel):
    """An omitted dimension is unspecified and does not select every table or VRF."""

    vrf: str | None = Field(None, description="Routing instance name.")
    afi_safi: str | None = Field(None, description="Address family for this operation.")
    table: str | None = Field(None, description="Routing table or view to inspect.")


class ReadRequest(StrictModel):
    """只读查询意图。执行前仍须检查设备、操作、参数和授权范围。"""

    request_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    device: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    scope: ReadScope = Field(default_factory=ReadScope)
    args: dict[str, Any] = Field(default_factory=dict)
    initiator: str | None = Field(default=None, min_length=1)
    proposer: str | None = Field(default=None, min_length=1)
    task_ref: str | None = Field(default=None, min_length=1)
