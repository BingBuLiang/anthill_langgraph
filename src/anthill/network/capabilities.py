"""Read operations and the semantics their adapters guarantee."""

import json
from collections.abc import Iterable
from typing import Annotated, ClassVar, Literal, Protocol

from pydantic import BeforeValidator, Field, IPvAnyNetwork, ValidationError, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import NegativeProofStatus
from anthill.contracts.errors import ContractViolation, UnsupportedCapability
from anthill.contracts.network import ReadRequest

READ_BGP_ROUTE = "READ_BGP_ROUTE"


class ReadCapability(Protocol):
    @property
    def operation(self) -> str: ...

    def validate_request(self, request: ReadRequest) -> None: ...


class CapabilityRegistry:
    def __init__(self, capabilities: Iterable[ReadCapability]) -> None:
        self._operations: dict[str, ReadCapability] = {}
        for capability in capabilities:
            if capability.operation in self._operations:
                raise ContractViolation(f"duplicate operation: {capability.operation}")
            self._operations[capability.operation] = capability

    @property
    def operations(self) -> frozenset[str]:
        return frozenset(self._operations)

    def get(self, operation: str) -> ReadCapability:
        try:
            return self._operations[operation]
        except KeyError:
            raise UnsupportedCapability(operation) from None


def _require_cidr(value: object) -> str:
    if isinstance(value, str):
        _, separator, length = value.partition("/")
        if separator and length.isascii() and length.isdecimal():
            return value
    raise ValueError("prefix must be a CIDR string")


type RoutePrefix = Annotated[IPvAnyNetwork, BeforeValidator(_require_cidr)]


class BgpRouteArgs(StrictModel):
    prefix: RoutePrefix


class BgpRouteScope(BgpRouteArgs):
    device: str = Field(min_length=1)
    vrf: str = Field(min_length=1)
    afi_safi: Literal["ipv4", "ipv6"]
    table: Literal["loc_rib"]

    @model_validator(mode="after")
    def validate_address_family(self) -> "BgpRouteScope":
        if self.afi_safi != f"ipv{self.prefix.version}":
            raise ValueError("prefix address family does not match afi_safi")
        return self

    @property
    def domain(self) -> str:
        # Encode each dimension unambiguously, including the exact prefix.
        parts = ["BGP_ROUTE", self.device, self.vrf, self.afi_safi, self.table, str(self.prefix)]
        return json.dumps(parts, separators=(",", ":"))


class BgpRouteCapability(StrictModel):
    """Selected BGP Loc-RIB routes exposed by one adapter response contract."""

    operation: ClassVar[str] = READ_BGP_ROUTE
    selection: ClassVar[str] = "selected"
    parser_version: str = Field(min_length=1)
    semantic_model_version: str = Field(min_length=1)
    negative_proof: NegativeProofStatus = NegativeProofStatus.UNKNOWN

    def requested_scope(self, request: ReadRequest) -> BgpRouteScope:
        try:
            args = BgpRouteArgs.model_validate(request.args)
            table = request.scope.table
            return BgpRouteScope.model_validate(
                {
                    "prefix": str(args.prefix),
                    "device": request.device,
                    "vrf": request.scope.vrf,
                    "afi_safi": request.scope.afi_safi,
                    "table": "loc_rib" if table == "loc-rib" else table,
                }
            )
        except ValidationError as exc:
            raise ContractViolation(f"invalid {self.operation} request parameters") from exc

    def validate_request(self, request: ReadRequest) -> None:
        self.requested_scope(request)
