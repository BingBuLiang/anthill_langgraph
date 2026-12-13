"""Bind address families and compare the precise selectors of authorized reads."""

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING
from ipaddress import ip_address, ip_network

from pydantic import ValidationError

from anthill.network.read_types import PrefixQuerySemantics
from anthill.network.reads import READ_CLI, ReadRequest, ReadScope
from anthill.network.read_types import InvestigationTarget
from anthill.network.capabilities import (
    READ_BGP_PEER,
    READ_BGP_ROUTE,
    READ_DEVICE_CONFIG,
    READ_IP_ROUTE,
    READ_VRRP_STATUS,
)

if TYPE_CHECKING:
    from collections.abc import Iterable
    from anthill.evidence.epochs import ContextEpochs
    from anthill.evidence.observation_records import ObservationRecord


_OPTION_SELECTORS = frozenset(
    {
        "vrf",
        "afi_safi",
        "stage",
        "table",
        "peer",
        "prefix",
        "policy_name",
        "interface",
        "vrid",
        "family",
        "sequence",
    }
)

def _read_target(
    device: str, scope: ReadScope, args: Mapping[str, object],
) -> InvestigationTarget | None:
    # `semantics` 是查询语义（怎么读），不参与目标身份比对，先摘出去。
    selectors = {key: value for key, value in args.items() if key != "semantics"}
    if not _OPTION_SELECTORS.issuperset(selectors):
        return None
    # 只接受标量；bool 是 int 的子类，必须单独排除，否则 True 会被当成 1。
    if any(
        isinstance(value, bool) or not isinstance(value, str | int)
        for value in selectors.values()
    ):
        return None
    try:
        return InvestigationTarget.model_validate(
            scope.model_dump() | {"device": device} | selectors
        )
    except ValidationError:
        return None


# Selectors defined by the read capabilities. Semantic subjects such as a
# policy name may coexist on a Goal target without being a query selector.
_NETWORK_READ_SELECTORS = {
    READ_BGP_PEER: ("vrf", "afi_safi", "peer"),
    READ_BGP_ROUTE: ("vrf", "afi_safi", "table", "peer", "prefix"),
    READ_IP_ROUTE: ("vrf", "afi_safi", "table", "prefix"),
}


def observation_grant_target(operation: str, target: InvestigationTarget) -> InvestigationTarget:
    fields = _NETWORK_READ_SELECTORS.get(operation)
    if fields is None:
        return target
    selectors = {name: getattr(target, name) for name in fields}
    if operation == READ_BGP_ROUTE and target.stage is not None:
        stage_tables = {
            "bgp_import": {"adj_rib_in_pre_policy", "adj_rib_in_post_policy"},
            "bgp_export": {"adj_rib_out"},
        }
        if target.table not in stage_tables.get(target.stage, ()):
            # A stage without a matching read view does not authorize one implicitly.
            selectors["stage"] = target.stage
    return InvestigationTarget(device=target.device, **selectors)


def observation_target(request: ReadRequest) -> InvestigationTarget | None:
    """Map the actual query scope without borrowing selectors from a premise."""
    if request.operation in {READ_CLI, READ_DEVICE_CONFIG, READ_VRRP_STATUS}:
        if request.operation == READ_VRRP_STATUS and request.args:
            return None
        return InvestigationTarget(device=request.device) if request.scope == ReadScope() else None
    prefix_semantics = request.args.get("semantics", PrefixQuerySemantics.EXACT_PREFIX)
    if (
        not isinstance(prefix_semantics, str)
        or prefix_semantics.casefold() != PrefixQuerySemantics.EXACT_PREFIX
    ):
        return None
    return _read_target(request.device, request.scope, request.args)


def read_option_key(request: ReadRequest) -> str:
    # A BGP config read fetches a device section regardless of the serving Claim's selectors.
    scope = None if request.operation == READ_DEVICE_CONFIG else request.scope.model_dump()
    return json.dumps([request.operation, request.device, scope, request.args or {}],
                      sort_keys=True, separators=(",", ":"))


def unique_afi_from_prefix(value: object) -> str | None:
    """Return ipv4/ipv6 only when a legal address or prefix uniquely determines it."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        version = ip_network(text, strict=False).version if "/" in text else ip_address(text).version
    except ValueError:
        return None
    return f"ipv{version}"


def bind_unique_afi(request: ReadRequest) -> ReadRequest:
    """Fill missing AFI from a unique prefix; never guess VRF or overwrite a declared family."""
    family = unique_afi_from_prefix(request.args.get("prefix"))
    if family is None or request.scope.afi_safi is not None:
        return request
    return request.model_copy(update={
        "scope": request.scope.model_copy(update={"afi_safi": family}),
    })


def pre_policy_view_key(request: ReadRequest) -> tuple[str, str, str, str] | None:
    """One device/session/family capability, independent of the requested prefix."""
    peer = request.args.get("peer")
    if (
        request.operation == READ_BGP_ROUTE and request.scope.table == "adj_rib_in_pre_policy"
        and isinstance(peer, str) and request.scope.afi_safi
    ):
        return request.device, request.scope.vrf or "default", request.scope.afi_safi, peer
    return None


def current_network_view_status(
    observations: "Iterable[ObservationRecord]", epochs: "ContextEpochs",
) -> dict[tuple[str, str, str, str], str]:
    """Use actually committed, already authorized captures of the same deployment."""
    state = {}
    for row in observations:
        if (
            row.request is None or row.truncated
            or (key := pre_policy_view_key(row.request)) is None
            or any(value is not None and row.payload.get(name) != value
                   for name, value in epochs.model_dump().items())
        ):
            continue
        if row.normalization_error == "BGP_PRE_POLICY_VIEW_UNAVAILABLE":
            state[key] = "UNSUPPORTED"
        elif row.normalization_status == "READY":
            state[key] = "SUPPORTED"
    return state


def network_view_hints(observations: "Iterable[ObservationRecord]", epochs: "ContextEpochs") -> list[dict]:
    return [
        {
            "device": device, "operation": READ_BGP_ROUTE, "table": "adj_rib_in_pre_policy",
            "vrf": vrf, "afi_safi": family, "peer": peer, "status": status,
        }
        for (device, vrf, family, peer), status in list(
            current_network_view_status(observations, epochs).items()
        )[-12:]
    ]
