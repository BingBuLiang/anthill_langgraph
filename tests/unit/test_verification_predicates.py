import pytest
from pydantic import ValidationError

from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.enums import ObjectType, PredicateName
from anthill.contracts.errors import ContractViolation, InvalidClaim
from anthill.verification.args import EqualsArgs, ExistsArgs, PolicyEvaluatesToArgs
from anthill.verification.objects import BgpPeerIdentity, ObjectSchemaRegistry
from anthill.verification.predicates import PredicateRegistry, PredicateSpec, build_first_registry

ROUTE = ObjectRef(
    object_type=ObjectType.BGP_ROUTE,
    identity={
        "device": "CE",
        "vrf": "default",
        "afi_safi": "ipv4",
        "table": "loc_rib",
        "prefix": "192.0.2.0/24",
    },
)
PEER = ObjectRef(
    object_type=ObjectType.BGP_PEER,
    identity={"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": "192.0.2.1"},
)


@pytest.mark.parametrize(("args", "expected"), [({}, "selected"), ({"selection": "any"}, "any")])
def test_exists_registry_returns_typed_args(args, expected) -> None:
    claim = AtomicClaim(
        predicate=PredicateName.EXISTS, subject=ROUTE, scope=ClaimScope(device="CE"), args=args
    )

    spec, parsed = build_first_registry().validate(claim)

    assert spec.checker_id == "core.exists.v1"
    assert isinstance(parsed, ExistsArgs)
    assert parsed.selection == expected


@pytest.mark.parametrize(
    ("supplied", "canonical"),
    [
        ("Established", "Established"),
        ("ESTABLISHED", "Established"),
        ("OPEN_CONFIRM", "OpenConfirm"),
    ],
)
def test_equals_uses_object_attribute_schema(supplied, canonical) -> None:
    claim = AtomicClaim(
        predicate=PredicateName.EQUALS,
        subject=PEER,
        scope=ClaimScope(device="CE"),
        args={"attribute": "session_state", "expected": supplied},
    )
    objects = ObjectSchemaRegistry()

    assert isinstance(objects.validate_claim(claim), BgpPeerIdentity)
    spec, parsed = build_first_registry(objects).validate(claim)

    assert spec.checker_id == "core.equals.v1"
    assert isinstance(parsed, EqualsArgs)
    assert parsed.expected == canonical
    assert claim.args["expected"] == supplied


@pytest.mark.parametrize(
    ("predicate", "subject", "args", "detail"),
    [
        (PredicateName.EXISTS, ROUTE, {"selection": "all"}, "selection"),
        (PredicateName.EXISTS, ROUTE, {"unexpected": "selected"}, "unexpected"),
        (PredicateName.EQUALS, PEER, {"attribute": "session_state"}, "expected"),
        (
            PredicateName.EQUALS,
            PEER,
            {"attribute": "session_state", "expected": b"Idle"},
            "expected",
        ),
        (PredicateName.EQUALS, PEER, {"attribute": "session_state", "expected": "  "}, "expected"),
        (PredicateName.EQUALS, PEER, {"attribute": "foo", "expected": "Idle"}, "unknown attribute"),
        (
            PredicateName.EQUALS,
            PEER,
            {"attribute": "session_state", "expected": "Connected"},
            "BGP_PEER.session_state",
        ),
        (
            PredicateName.EQUALS,
            ROUTE,
            {"attribute": "foo", "expected": "true"},
            "not applicable to object type",
        ),
        # POLICY_EVALUATES_TO is registered, but only for ROUTING_POLICY; a claim
        # about a BGP route must be rejected on object-type applicability.
        (PredicateName.POLICY_EVALUATES_TO, ROUTE, {}, "not applicable to object type"),
    ],
)
def test_invalid_claim_is_a_contract_error(predicate, subject, args, detail) -> None:
    claim = AtomicClaim(
        predicate=predicate, subject=subject, args=args, scope=ClaimScope(device="CE")
    )

    with pytest.raises(ContractViolation, match=detail) as exc_info:
        build_first_registry().validate(claim)

    assert isinstance(exc_info.value, InvalidClaim)
    assert exc_info.value.code == "INVALID_CLAIM"


def test_unregistered_predicate_is_rejected_before_args_are_parsed() -> None:
    claim = AtomicClaim(
        predicate=PredicateName.EXISTS, subject=ROUTE, scope=ClaimScope(device="CE"), args={}
    )

    with pytest.raises(InvalidClaim, match="predicate not registered"):
        PredicateRegistry().validate(claim)


def test_equals_object_attribute_validation_even_if_subject_type_is_registered() -> None:
    registry = PredicateRegistry()
    spec = PredicateSpec(
        PredicateName.EQUALS, frozenset({ObjectType.BGP_ROUTE}), EqualsArgs, "core.equals.v1"
    )
    registry.register(spec)
    claim = AtomicClaim(
        predicate=PredicateName.EQUALS,
        subject=ROUTE,
        scope=ClaimScope(device="CE"),
        args={"attribute": "foo", "expected": "true"},
    )

    with pytest.raises(InvalidClaim, match="unknown attribute 'foo' for BGP_ROUTE"):
        registry.validate(claim)
    with pytest.raises(ContractViolation, match="duplicate predicate: EQUALS"):
        registry.register(spec)


def test_policy_args_are_available_as_a_standalone_schema() -> None:
    args = PolicyEvaluatesToArgs.model_validate(
        {"expected_action": "DENY", "input_prefix": "2001:0db8::/32", "policy_name": "FROM-ISP"}
    )

    assert args.input_prefix == "2001:db8::/32"
    assert args.expected_action == "DENY"


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("expected_action", "REJECT"),
        ("input_prefix", "192.0.2.0"),
        ("input_prefix", "192.0.2.1/24"),
        ("input_prefix", b"192.0.2.0/24"),
        ("policy_name", ""),
        ("policy_name", "  "),
    ],
)
def test_invalid_policy_args_rejected(field, invalid) -> None:
    args = {"expected_action": "PERMIT", "input_prefix": "192.0.2.0/24", "policy_name": "FROM-ISP"}
    with pytest.raises(ValidationError, match=field):
        PolicyEvaluatesToArgs.model_validate(args | {field: invalid})
