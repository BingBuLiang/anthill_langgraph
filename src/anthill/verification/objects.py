"""Typed identities and scope checks for the first verification objects."""

from collections.abc import Mapping
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, IPvAnyAddress, ValidationError, model_validator

from anthill.contracts.addressing import RoutePrefix
from anthill.contracts.base import StrictModel
from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.enums import ObjectType
from anthill.contracts.errors import ContractViolation

type IPFamily = Literal["ipv4", "ipv6"]


def _require_name(value: object) -> str:
    if isinstance(value, str) and value and value == value.strip():
        return value
    raise ValueError("name must be non-empty with no surrounding whitespace")


def _parse_decimal(value: object) -> int:
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    if type(value) is int:
        return value
    raise ValueError("expected a decimal integer")


def _normalize_family(value: str) -> str:
    if value in ("ipv4_unicast", "ipv6_unicast", "ipv4-unicast", "ipv6-unicast"):
        return value[:4]
    return value


def _normalize_table(value: str) -> str:
    return "loc_rib" if value == "loc-rib" else value


type IdentityName = Annotated[str, BeforeValidator(_require_name)]
type IdentityNumber = Annotated[int, BeforeValidator(_parse_decimal)]
type BgpFamily = Annotated[IPFamily, BeforeValidator(_normalize_family)]
type LocRib = Annotated[Literal["loc_rib"], BeforeValidator(_normalize_table)]


class ObjectIdentity(StrictModel):
    """Base identity for an object on one device."""

    device: IdentityName


class BgpRouteIdentity(ObjectIdentity):
    """Exact unicast prefix in the Loc-RIB, grouped by VRF and address family."""

    vrf: IdentityName
    afi_safi: BgpFamily
    table: LocRib
    prefix: RoutePrefix

    @model_validator(mode="after")
    def validate_prefix_family(self) -> "BgpRouteIdentity":
        if self.afi_safi != f"ipv{self.prefix.version}":
            raise ValueError("prefix address family does not match afi_safi")
        return self


class BgpPeerIdentity(ObjectIdentity):
    vrf: IdentityName
    afi_safi: BgpFamily
    # The neighbor transport can use a different address family.
    peer: Annotated[IPvAnyAddress, BeforeValidator(_require_name)]


class RouteMapEntryIdentity(ObjectIdentity):
    policy_name: IdentityName
    sequence: IdentityNumber = Field(gt=0)


class VrrpInstanceIdentity(ObjectIdentity):
    interface: IdentityName
    vrid: IdentityNumber = Field(ge=1, le=255)
    family: IPFamily


_DEFAULT_SCHEMAS: Mapping[ObjectType, type[ObjectIdentity]] = {
    ObjectType.BGP_ROUTE: BgpRouteIdentity,
    ObjectType.BGP_PEER: BgpPeerIdentity,
    ObjectType.ROUTE_MAP_ENTRY: RouteMapEntryIdentity,
    ObjectType.VRRP_INSTANCE: VrrpInstanceIdentity,
}
_SCOPE_FIELDS = ("device", "vrf", "afi_safi", "table")


class IncompleteObjectIdentity(ContractViolation):
    """Signals which identity fields must be resolved by object discovery."""

    def __init__(self, object_type: ObjectType, missing_keys: frozenset[str]) -> None:
        self.object_type = object_type
        self.missing_keys = missing_keys
        keys = ", ".join(sorted(missing_keys))
        super().__init__(
            f"{object_type.value}: missing object identity keys: {keys}. Discover the object first."
        )


class ObjectSchemaRegistry:
    """Register identity schemas separately from predicates and read capabilities."""

    def __init__(self) -> None:
        self._schemas = dict(_DEFAULT_SCHEMAS)

    def register(self, object_type: ObjectType, schema: type[ObjectIdentity]) -> None:
        if object_type in self._schemas:
            raise ContractViolation(f"duplicate object schema: {object_type.value}")
        self._schemas[object_type] = schema

    def validate_object(self, ref: ObjectRef, scope: ClaimScope | None = None) -> ObjectIdentity:
        """Validate a complete reference and any supplied Claim scope."""
        schema = self._schemas.get(ref.object_type)
        if schema is None:
            raise ContractViolation(f"object type not registered: {ref.object_type.value}")

        required = {name for name, field in schema.model_fields.items() if field.is_required()}
        missing = required - ref.identity.keys()
        if missing:
            raise IncompleteObjectIdentity(ref.object_type, frozenset(missing))
        extra = ref.identity.keys() - schema.model_fields.keys()
        if extra:
            raise ContractViolation(f"unexpected object identity keys: {', '.join(sorted(extra))}")

        try:
            identity = schema.model_validate(ref.identity)
        except ValidationError as exc:
            details = ", ".join(
                f"{'.'.join(map(str, error['loc'])) or 'identity'}: {error['msg']}"
                for error in exc.errors()
            )
            raise ContractViolation(f"{ref.object_type.value}: {details}") from exc
        if scope is not None:
            self._validate_scope(identity, scope)
        return identity

    def validate_claim(self, claim: AtomicClaim) -> ObjectIdentity:
        """Validate the subject and scope of a claim before predicate validation."""
        return self.validate_object(claim.subject, claim.scope)

    @staticmethod
    def _validate_scope(identity: ObjectIdentity, scope: ClaimScope) -> None:
        fields = identity.model_dump()
        for name in _SCOPE_FIELDS:
            supplied = getattr(scope, name)
            if supplied is None:
                continue
            try:
                _require_name(supplied)
            except ValueError as exc:
                raise ContractViolation(f"invalid claim scope {name}: {exc}") from exc

            expected = fields.get(name)
            if name == "afi_safi":
                supplied = _normalize_family(supplied)
                if isinstance(identity, VrrpInstanceIdentity):
                    expected = identity.family
            elif name == "table":
                supplied = _normalize_table(supplied)

            if expected is not None and supplied != expected:
                raise ContractViolation(f"claim scope {name} conflicts with object identity")


_DEFAULT_REGISTRY = ObjectSchemaRegistry()


def validate_object(ref: ObjectRef, scope: ClaimScope | None = None) -> ObjectIdentity:
    """Validate a reference against the built-in object schemas."""
    return _DEFAULT_REGISTRY.validate_object(ref, scope)
