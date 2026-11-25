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

`PredicateName` 声明了七种谓词，但 `build_first_registry()` 目前只注册三条 spec：

| 谓词 / 对象类型 | 是否有 Checker | 说明 |
| --- | --- | --- |
| `EXISTS` / `BGP_ROUTE` | ✅ `core.exists.v1` | 闭域存在性，负向证明需要完整覆盖 |
| `EQUALS` / `BGP_PEER` | ✅ `core.equals.v1` | 单对象属性型；负向证明是“观测到另一个取值” |
| `POLICY_EVALUATES_TO` / `ROUTING_POLICY` | ✅ FRR 前缀模型 | 需注入 `SemanticsProfile`，见下 |
| `IN_SET` / `COMPARE` / `RELATION_EXISTS` / `SET_CONTAINS` | ❌ | **枚举预留，未注册任何类型** |

未注册的 `(谓词, 对象类型)` 组合会在 `PredicateRegistry.validate()` 抛 `InvalidClaim`；
即使注册了，没有同名 `checker_id` 的 Checker 也会在 Admission 阶段被判
`CHECKER_UNAVAILABLE`。

因此：**不得在 Capability 列表、规划提示或文档中把这四个谓词显示为可用**。
它们只是契约层的占位符，等待真实能力（`RELATION_EXISTS` 依赖配置依赖关系生产者，
见 T14）落地后再注册。

`EQUALS` 只注册到 `BGP_PEER` 上，而且只有 `PEER_EQUALS_ATTRIBUTES` 里的属性可裁决。
它的证据需求与 `EXISTS` 完全不同：不需要枚举，也就没有“闭域”这个前提
（详见 `checkers/core.py` 与 `peer_support.py`）。语义模型版本（μ）按对象类型
固定进验证上下文，否则会话证据会被判为“不适用于路由的语义版本”。

`POLICY_EVALUATES_TO` 的语义档由 Runtime Registry 解析。预检依据可信配置证据、
设备版本及视图绑定 Profile，Runtime 与 Checker 核验 pin。YAML 中的平台版本
认证依赖相应的外部一致性测试。

**注册键不参与 Claim 身份**

`stable_claim_id()` 由规范化后的 `(predicate, subject, args, scope, polarity)` 计算，
与注册表的字典键无关。二维化只改变"哪个 spec 能被找到"，不改变任何 Claim 的内容，
因此既有 Claim ID 必须保持不变（`tests/unit/test_verification_predicates.py`
有一条硬编码基线用例守护这一点）。
"""


from dataclasses import dataclass

from pydantic import ValidationError

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import ObjectType, PredicateName
from anthill.contracts.errors import ContractViolation, InvalidClaim
from anthill.network.capabilities import READ_BGP_PEER, READ_BGP_ROUTE, READ_DEVICE_CONFIG
from anthill.verification.args import EqualsArgs, ExistsArgs, PolicyEvaluatesToArgs
from anthill.verification.checkers.policy import FRR_PREFIX_MODEL
from anthill.verification.objects import ObjectSchemaRegistry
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


        if isinstance(args, EqualsArgs):
            try:
                expected = self._objects.validate_attribute_value(
                    object_type, args.attribute, args.expected
                )
            except ContractViolation as exc:
                raise InvalidClaim(str(exc)) from exc
            args = args.model_copy(update={"expected": expected})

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
            checker_version="2",
            semantic_model=FRR_PREFIX_MODEL,
        )
    )
    return registry
