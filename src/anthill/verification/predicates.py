"""Predicate schemas and checker identifiers for verification."""

from dataclasses import dataclass

from pydantic import ValidationError

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import ObjectType, PredicateName
from anthill.contracts.errors import ContractViolation, InvalidClaim
from anthill.verification.args import EqualsArgs, ExistsArgs, PolicyEvaluatesToArgs
from anthill.verification.objects import ObjectSchemaRegistry


@dataclass(frozen=True)
class PredicateSpec:
    """Schema and dispatch identifier for a predicate."""

    name: PredicateName
    subject_types: frozenset[ObjectType]
    args_model: type[StrictModel]
    checker_id: str


class PredicateRegistry:
    def __init__(self, objects: ObjectSchemaRegistry | None = None) -> None:
        self._specs: dict[PredicateName, PredicateSpec] = {}
        self._objects = objects if objects is not None else ObjectSchemaRegistry()

    def register(self, spec: PredicateSpec) -> None:
        if spec.name in self._specs:
            raise ContractViolation(f"duplicate predicate: {spec.name.value}")
        self._specs[spec.name] = spec

    def validate(self, claim: AtomicClaim) -> tuple[PredicateSpec, StrictModel]:
        """Validate predicate applicability and arguments after subject validation."""
        spec = self._specs.get(claim.predicate)
        if spec is None:
            raise InvalidClaim(f"predicate not registered: {claim.predicate.value}")

        object_type = claim.subject.object_type
        if object_type not in spec.subject_types:
            raise InvalidClaim(
                f"predicate not applicable to object type: {spec.name.value} on {object_type.value}"
            )

        try:
            args = spec.args_model.model_validate(claim.args)
        except ValidationError as exc:
            details = ", ".join(
                f"{'.'.join(map(str, error['loc'])) or 'args'}: {error['msg']}"
                for error in exc.errors()
            )
            raise InvalidClaim(f"invalid predicate args for {spec.name.value}: {details}") from exc

        if isinstance(args, EqualsArgs):
            try:
                expected = self._objects.validate_attribute_value(
                    object_type, args.attribute, args.expected
                )
            except ContractViolation as exc:
                raise InvalidClaim(str(exc)) from exc
            args = args.model_copy(update={"expected": expected})

        return spec, args


def build_first_registry(objects: ObjectSchemaRegistry | None = None) -> PredicateRegistry:
    registry = PredicateRegistry(objects)
    registry.register(
        PredicateSpec(
            name=PredicateName.EXISTS,
            subject_types=frozenset({ObjectType.BGP_ROUTE}),
            args_model=ExistsArgs,
            checker_id="core.exists.v1",
        )
    )
    registry.register(
        PredicateSpec(
            name=PredicateName.EQUALS,
            subject_types=frozenset({ObjectType.BGP_PEER}),
            args_model=EqualsArgs,
            checker_id="core.equals.v1",
        )
    )
    registry.register(
        PredicateSpec(
            name=PredicateName.POLICY_EVALUATES_TO,
            subject_types=frozenset({ObjectType.ROUTING_POLICY}),
            args_model=PolicyEvaluatesToArgs,
            checker_id="frr.route-map-prefix-exact.v1",
        )
    )
    return registry
