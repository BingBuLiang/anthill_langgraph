import pytest
from pydantic import ValidationError

from anthill.case.orchestration.verification_admission import stable_claim_id
from anthill.contracts.base import StrictModel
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
    spec = PredicateSpec(PredicateName.EQUALS, ObjectType.BGP_ROUTE, EqualsArgs, "core.equals.v1")
    registry.register(spec)
    claim = AtomicClaim(
        predicate=PredicateName.EQUALS,
        subject=ROUTE,
        scope=ClaimScope(device="CE"),
        args={"attribute": "foo", "expected": "true"},
    )

    with pytest.raises(InvalidClaim, match="unknown attribute 'foo' for BGP_ROUTE"):
        registry.validate(claim)
    with pytest.raises(ContractViolation, match=r"duplicate predicate specification: \(EQUALS"):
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


# ------------------------------- 注册键：一条谓词 × 一个对象类型


class _EntryExistsArgs(StrictModel):
    r"""`ROUTE_MAP_ENTRY` 的存在性只问“这条 entry 在不在”，不需要路由 selection。

    这个空模型是刻意造的：它证明同一个 `EXISTS` 在两个对象类型上可以带**不同的
    参数 Schema**，而不只是同一个 Schema 被复用两次。
    """


_ENTRY = ObjectRef(
    object_type=ObjectType.ROUTE_MAP_ENTRY,
    # `ObjectRef.identity` 只接受字符串；`sequence` 由身份 Schema 转成整数并校验 >0。
    identity={"device": "CE", "policy_name": "FROM-ISP", "sequence": "5"},
)


def test_same_predicate_different_object_types_are_registered_separately() -> None:
    r"""`EXISTS` 可以同时注册在 `BGP_ROUTE` 与 `ROUTE_MAP_ENTRY` 上。

    两者的证明义务不同（路由表覆盖 vs 配置节覆盖），所以是两条 spec、两个
    `checker_id`，而不是一条 spec 加一个对象类型集合。
    """
    registry = PredicateRegistry()
    registry.register(
        PredicateSpec(PredicateName.EXISTS, ObjectType.BGP_ROUTE, ExistsArgs, "core.exists.v1")
    )
    registry.register(
        PredicateSpec(
            PredicateName.EXISTS,
            ObjectType.ROUTE_MAP_ENTRY,
            _EntryExistsArgs,
            "core.config_entry_exists.v1",
        )
    )

    route_spec, route_args = registry.validate(
        AtomicClaim(
            predicate=PredicateName.EXISTS, subject=ROUTE, scope=ClaimScope(device="CE"), args={}
        )
    )
    entry_spec, entry_args = registry.validate(
        AtomicClaim(
            predicate=PredicateName.EXISTS, subject=_ENTRY, scope=ClaimScope(device="CE"), args={}
        )
    )

    assert route_spec.checker_id == "core.exists.v1"
    assert entry_spec.checker_id == "core.config_entry_exists.v1"
    assert isinstance(route_args, ExistsArgs)
    assert isinstance(entry_args, _EntryExistsArgs)
    # 同一谓词，两个对象类型都在册。
    assert registry.registered_types(PredicateName.EXISTS) == frozenset(
        {ObjectType.BGP_ROUTE, ObjectType.ROUTE_MAP_ENTRY}
    )


def test_duplicate_predicate_object_pair_is_rejected() -> None:
    r"""重复的是 `(谓词, 对象类型)`，不是谓词名。"""
    registry = PredicateRegistry()
    spec = PredicateSpec(
        PredicateName.EXISTS, ObjectType.BGP_ROUTE, ExistsArgs, "core.exists.v1"
    )
    registry.register(spec)

    with pytest.raises(
        ContractViolation, match=r"duplicate predicate specification: \(EXISTS, BGP_ROUTE\)"
    ):
        registry.register(spec)


def test_lookup_always_requires_the_object_type() -> None:
    r"""lookup 不接受“只给谓词名”：同谓词多条 spec 时取第一条会取错证明义务。"""
    registry = build_first_registry()

    assert registry.get(PredicateName.EXISTS, ObjectType.BGP_ROUTE) is not None
    # 已注册但没注册到这个类型：不是“不存在”，是“这条组合不存在”。
    assert registry.get(PredicateName.EXISTS, ObjectType.ROUTE_MAP_ENTRY) is None
    with pytest.raises(InvalidClaim, match=r"registered only for BGP_ROUTE"):
        registry.require(PredicateName.EXISTS, ObjectType.ROUTE_MAP_ENTRY)


def test_unregistered_predicate_and_unregistered_pair_read_differently() -> None:
    r"""两种缺失的下一步不同，错误信息必须分开（Q8 的失败阶段原则）。"""
    registry = build_first_registry()

    with pytest.raises(InvalidClaim, match="predicate not registered: RELATION_EXISTS"):
        registry.require(PredicateName.RELATION_EXISTS, ObjectType.BGP_PEER)
    with pytest.raises(InvalidClaim, match="registered only for ROUTING_POLICY"):
        registry.require(PredicateName.POLICY_EVALUATES_TO, ObjectType.BGP_ROUTE)


def test_specifications_are_ordered_by_predicate_then_object_type() -> None:
    r"""规划提示依赖稳定顺序：同一谓词的多个对象类型相邻且按类型名排序。"""
    registry = PredicateRegistry()
    for subject_type in (ObjectType.ROUTE_MAP_ENTRY, ObjectType.BGP_ROUTE):
        registry.register(
            PredicateSpec(PredicateName.EXISTS, subject_type, ExistsArgs, "core.exists.v1")
        )
    registry.register(
        PredicateSpec(PredicateName.EQUALS, ObjectType.BGP_PEER, EqualsArgs, "core.equals.v1")
    )

    keys = [(spec.name.value, spec.subject_type.value) for spec in registry.specifications]

    assert keys == [("EQUALS", "BGP_PEER"), ("EXISTS", "BGP_ROUTE"), ("EXISTS", "ROUTE_MAP_ENTRY")]


def test_registry_key_does_not_change_an_existing_claim_id() -> None:
    r"""注册键是查找表的键，不是 Claim 身份的一部分。

    这里硬编码 T08 之前的 Claim ID：二维化若意外改动了 Claim 规范化（例如把
    对象类型集合写进 args、或调整 subject 投影），这条会立刻失败。
    """
    claim = AtomicClaim(
        predicate=PredicateName.EXISTS, subject=ROUTE, scope=ClaimScope(device="CE"), args={}
    )

    assert (
        stable_claim_id("case:demo", claim)
        == "claim:54043c1290f1932d0f370d1610da22edb1d2fd622520c8c9a84c53a4f892ac11"
    )
