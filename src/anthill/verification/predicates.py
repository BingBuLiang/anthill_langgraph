"""Predicate schemas and checker identifiers for verification.

**注册单位是 `(谓词, 对象类型)`，不是一个谓词名。**

同一条逻辑谓词作用在不同对象类型上，证明义务完全不同：

```
EXISTS(BGP_ROUTE)        →  路由表覆盖 + 闭域条件
EXISTS(ROUTE_MAP_ENTRY)  →  配置节的完整覆盖
```

前者可以由一次 BGP 表读取回答，后者只能由配置快照回答。若按谓词名注册，第二个
组合根本写不进去（重复键）；若强行共用一条 spec，两者的证据需求会互相污染。
因此注册键是二元组，`PredicateSpec.subject_type` 是单值而不是集合——**一条 spec
只描述一个对象类型上的证明义务**。

**能力状态（T01 标注）：枚举预留 ≠ 可用谓词。**

`PredicateName` 声明了七种谓词，`build_first_registry()` 注册了对应组合的 spec
（Pilot-B 起新增 `EXISTS` / `IP_ROUTE`）：

| 谓词 / 对象类型 | 是否有 Checker | 说明 |
| --- | --- | --- |
| `EXISTS` / `BGP_ROUTE` | ✅ `core.exists.v1` | 闭域存在性，负向证明需要完整覆盖 |
| `EXISTS` / `IP_ROUTE` | ✅ `core.exists.v1` | zebra IP RIB / Linux FIB 的闭域存在性（Pilot-B） |
| `EQUALS` / `BGP_PEER` | ✅ `core.equals.v1` | 单对象属性型；负向证明是“观测到另一个取值” |
| `POLICY_EVALUATES_TO` / `ROUTING_POLICY` | ✅ FRR 前缀模型 | 需注入 `SemanticsProfile`，见下 |
| `IN_SET` | ✅ | BGP_PEER session_state |
| `RELATION_EXISTS` | ✅ | BGP_PEER 与 ROUTING_POLICY 的 FRR 显式绑定见证 |
| `COMPARE` | ✅ | VRRP_INSTANCE 生效优先级与整数常量比较 |
| `SET_CONTAINS` | ❌ | 缺少对应集合证据生产及覆盖契约 |

注册范围以实际证据生产能力和 Checker 证明契约为准。
"""


from dataclasses import dataclass

from pydantic import ValidationError

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import ObjectType, PredicateName
from anthill.contracts.errors import ContractViolation, InvalidClaim
from anthill.network.capabilities import (
    READ_BGP_PEER,
    READ_BGP_ROUTE,
    READ_DEVICE_CONFIG,
    READ_IP_ROUTE,
    READ_VRRP_STATUS,
)
from anthill.network.frr import (
    CONFIG_SEMANTIC_MODEL_VERSION,
    IP_ROUTE_SEMANTIC_MODEL_VERSION,
    PEER_SESSION_SEMANTIC_MODEL_VERSION,
    SEMANTIC_MODEL_VERSION,
    VRRP_SEMANTIC_MODEL_VERSION,
)
from anthill.verification.args import (
    CompareArgs,
    EqualsArgs,
    ExistsArgs,
    InSetArgs,
    PolicyEvaluatesToArgs,
    RelationExistsArgs,
)
from anthill.verification.checkers.policy import FRR_PREFIX_MODEL
from anthill.verification.objects import ObjectSchemaRegistry, RoutingPolicyIdentity
from anthill.verification.semantics import SemanticModelDescriptor

#: 注册键：一条谓词在一个对象类型上的证明义务。
PredicateKey = tuple[PredicateName, ObjectType]


@dataclass(frozen=True)
class PredicateSpec:
    """一条 `(谓词, 对象类型)` 组合的 Schema 与分派标识。

    `subject_type` 是单值：同一条谓词在不同对象类型上需要不同的 Checker 与
    证据需求，必须分别注册，不能共用一条 spec。
    """

    name: PredicateName
    subject_type: ObjectType
    args_model: type[StrictModel]
    checker_id: str
    semantic_model: SemanticModelDescriptor | None = None
    checker_version: str = "1"  # Implementation release, independent of model and dispatch ID.
    acquisition_operations: tuple[str, ...] = ()
    evidence_model_version: str | None = None
    checker_model_version: str | None = None
    proof_scope: str | None = None

    @property
    def key(self) -> PredicateKey:
        """注册键；同时用于错误信息与规划提示的排序。"""
        return (self.name, self.subject_type)


class PredicateRegistry:
    def __init__(self, objects: ObjectSchemaRegistry | None = None) -> None:
        self._specs: dict[PredicateKey, PredicateSpec] = {}
        self._objects = objects if objects is not None else ObjectSchemaRegistry()

    def identity_schema(self, object_type: ObjectType) -> dict[str, object]:
        return self._objects.identity_schema(object_type)

    def register(self, spec: PredicateSpec) -> None:
        if spec.key in self._specs:
            raise ContractViolation(
                "duplicate predicate specification: "
                f"({spec.name.value}, {spec.subject_type.value})"
            )
        self._specs[spec.key] = spec

    def get(self, name: PredicateName, subject_type: ObjectType) -> PredicateSpec | None:
        """按 `(谓词, 对象类型)` 取 spec；没有就是 `None`。

        刻意**不**提供只按谓词名的查找：同一谓词可能有多条 spec，取第一条会让
        调用方在不知情的情况下用错证明义务。
        """
        return self._specs.get((name, subject_type))

    def registered_types(self, name: PredicateName) -> frozenset[ObjectType]:
        """某谓词当前注册在哪几个对象类型上；用于生成可执行的错误说明。"""
        return frozenset(
            subject_type for (registered, subject_type) in self._specs if registered is name
        )

    def require(self, name: PredicateName, subject_type: ObjectType) -> PredicateSpec:
        """取 spec，缺失时抛带下一步说明的 `InvalidClaim`。

        Raises:
            InvalidClaim: 谓词完全未注册，或该谓词没有注册到这个对象类型上。
                两种情况的下一步不同（前者要注册谓词，后者要注册这一组合），
                因此错误信息分开写。
        """
        spec = self.get(name, subject_type)
        if spec is not None:
            return spec
        registered = self.registered_types(name)
        if not registered:
            raise InvalidClaim(f"predicate not registered: {name.value}")
        available = ", ".join(sorted(item.value for item in registered))
        raise InvalidClaim(
            f"predicate not applicable to object type: {name.value} on {subject_type.value}; "
            f"registered only for {available}"
        )

    @property
    def specifications(self) -> tuple[PredicateSpec, ...]:
        """按 `(谓词, 对象类型)` 排序的快照，供规划提示使用。

        排序固定，规划提示因此可复现：同一谓词的多个对象类型相邻出现。
        """
        return tuple(
            self._specs[key]
            for key in sorted(self._specs, key=lambda key: (key[0].value, key[1].value))
        )

    def validate(self, claim: AtomicClaim) -> tuple[PredicateSpec, StrictModel]:
        """Validate predicate applicability and arguments after subject validation."""
        object_type = claim.subject.object_type
        spec = self.require(claim.predicate, object_type)

        try:
            args = spec.args_model.model_validate(claim.args)
        except ValidationError as exc:
            details = ", ".join(
                f"{'.'.join(map(str, error['loc'])) or 'args'}: {error['msg']}"
                for error in exc.errors()
            )
            raise InvalidClaim(f"invalid predicate args for {spec.name.value}: {details}") from exc


        if isinstance(args, (EqualsArgs, InSetArgs)):
            values = [args.expected] if isinstance(args, EqualsArgs) else args.expected_values
            try:
                normalized = sorted({
                    self._objects.validate_attribute_value(object_type, args.attribute, value)
                    for value in values
                })
            except ContractViolation as exc:
                raise InvalidClaim(str(exc)) from exc
            args = args.model_copy(update=(
                {"expected": normalized[0]} if isinstance(args, EqualsArgs)
                else {"expected_values": normalized}
            ))

        if isinstance(args, RelationExistsArgs):
            if args.policy.object_type is not ObjectType.ROUTING_POLICY:
                raise InvalidClaim("route-map binding requires a ROUTING_POLICY endpoint")
            policy = self._objects.validate_object(args.policy)
            peer = self._objects.validate_claim(claim)
            if (
                not isinstance(policy, RoutingPolicyIdentity)
                or policy.stage not in {"bgp_import", "bgp_export"}
                or policy.afi_safi != "ipv4"
                or any(getattr(policy, field) != getattr(peer, field, None)
                       for field in ("device", "vrf", "afi_safi"))
            ):
                raise InvalidClaim(
                    "binding endpoints must share device, VRF and IPv4 unicast scope, "
                    "with an explicit import/export direction"
                )
            args = args.model_copy(update={"policy": args.policy.model_copy(
                update={"identity": policy.model_dump(mode="json")}
            )})

        if isinstance(args, PolicyEvaluatesToArgs):
            if args.policy_name != claim.subject.identity.get("policy_name"):
                raise InvalidClaim("policy_name must equal routing policy object identity")

        return spec, args


def build_first_registry(objects: ObjectSchemaRegistry | None = None) -> PredicateRegistry:
    registry = PredicateRegistry(objects)
    registry.register(
        PredicateSpec(
            name=PredicateName.EXISTS,
            subject_type=ObjectType.BGP_ROUTE,
            args_model=ExistsArgs,
            checker_id="core.exists.v1",
            acquisition_operations=(READ_BGP_ROUTE,),
            evidence_model_version=SEMANTIC_MODEL_VERSION,
            proof_scope=(
                "Use selection=any for adj_rib_in_pre_policy membership; other views use selected. "
                "Pre-policy membership observes receiver input only. "
                "For a destination address use a host prefix (/32 or /128) to test coverage. "
                "A network prefix tests an exact match."
            ),
            checker_version="3",
        )
    )
    registry.register(
        PredicateSpec(
            name=PredicateName.EXISTS,
            subject_type=ObjectType.IP_ROUTE,
            args_model=ExistsArgs,
            checker_id="core.exists.v1",
            acquisition_operations=(READ_IP_ROUTE,),
            evidence_model_version=IP_ROUTE_SEMANTIC_MODEL_VERSION,
            proof_scope=(
                "Installed zebra IP RIB / Linux FIB. Route proof supports selection=selected."
            ),
            checker_version="2",
        )
    )
    registry.register(
        PredicateSpec(
            name=PredicateName.EQUALS,
            subject_type=ObjectType.BGP_PEER,
            args_model=EqualsArgs,
            checker_id="core.equals.v1",
            acquisition_operations=(READ_BGP_PEER,),
            evidence_model_version=PEER_SESSION_SEMANTIC_MODEL_VERSION,
            proof_scope="Observed single-peer FSM session_state.",
            checker_version="2",
        )
    )
    registry.register(
        PredicateSpec(
            name=PredicateName.POLICY_EVALUATES_TO,
            subject_type=ObjectType.ROUTING_POLICY,
            args_model=PolicyEvaluatesToArgs,
            checker_id=FRR_PREFIX_MODEL.evaluator_id,
            acquisition_operations=(READ_DEVICE_CONFIG,),
            evidence_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
            proof_scope=(
                "Omit expected_action to deterministically evaluate policy_action and "
                "policy_sequence without guessing; supply expected_action only to test a "
                "specific PERMIT/DENY assertion. Also verify peer binding with RELATION_EXISTS."
            ),
            checker_version="2",
            semantic_model=FRR_PREFIX_MODEL,
        )
    )
    registry.register(PredicateSpec(
        PredicateName.RELATION_EXISTS, ObjectType.BGP_PEER, RelationExistsArgs,
        "core.route-map-bound-to-peer.v1", acquisition_operations=(READ_DEVICE_CONFIG,),
        checker_model_version="frr-explicit-peer-policy-binding-v1",
        evidence_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
        proof_scope="FRR bgpd IPv4 unicast explicit import/export binding. Positive witness only.",
    ))
    registry.register(PredicateSpec(
        PredicateName.IN_SET, ObjectType.BGP_PEER, InSetArgs, "core.in-set.v1",
        acquisition_operations=(READ_BGP_PEER,),
        evidence_model_version=PEER_SESSION_SEMANTIC_MODEL_VERSION,
        proof_scope="Nonempty set of supported single-peer FSM session_state values.",
    ))
    registry.register(PredicateSpec(
        PredicateName.COMPARE, ObjectType.VRRP_INSTANCE, CompareArgs, "core.compare-priority.v1",
        acquisition_operations=(READ_VRRP_STATUS,),
        evidence_model_version=VRRP_SEMANTIC_MODEL_VERSION,
        proof_scope=(
            "FRR effective_priority for one VRRP instance, scale 0..255. "
            "Requires a working vrrpd read and an explicit observation."
        ),
    ))
    return registry
