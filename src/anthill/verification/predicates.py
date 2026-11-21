"""Predicate schemas and checker identifiers for verification.

**能力状态（T01 标注）：枚举预留 ≠ 可用谓词。**

`PredicateName` 声明了七种谓词，但 `build_first_registry()` 目前只注册三个：

| 谓词 | 是否注册 | 是否有 Checker | 说明 |
| --- | --- | --- | --- |
| `EXISTS` | ✅ | ✅ `core.exists.v1` | 可用于 `BGP_ROUTE` |
| `EQUALS` | ✅ | ✅ `core.equals.v1` | 可用于 `BGP_PEER` |
| `POLICY_EVALUATES_TO` | ✅ | ✅ FRR 前缀模型 | 需注入 `SemanticsProfile`，见下 |
| `IN_SET` | ❌ | ❌ | **枚举预留，未注册** |
| `COMPARE` | ❌ | ❌ | **枚举预留，未注册** |
| `RELATION_EXISTS` | ❌ | ❌ | **枚举预留，未注册** |
| `SET_CONTAINS` | ❌ | ❌ | **枚举预留，未注册** |

未注册的谓词会在 `PredicateRegistry.validate()` 抛 `InvalidClaim`；即使强行注册，
没有同名 `checker_id` 的 Checker 也会在 Admission 阶段被判 `CHECKER_UNAVAILABLE`。

因此：**不得在 Capability 列表、规划提示或文档中把这四个谓词显示为可用**。
它们只是契约层的占位符，等待真实能力（`RELATION_EXISTS` 依赖配置依赖关系生产者，
见 T14）落地后再注册。

`POLICY_EVALUATES_TO` 虽然已注册且有 Checker，但其 Checker 需要
`SemanticsProfile` 才能工作；`VerificationHost` 当前以空 profile 表构造
（`case/application.py` 未传 `profiles=`），因此实际运行会返回
`UNKNOWN` + `SEMANTIC_PROFILE_UNCONFIRMED`（见 `checkers/runtime.py` 的
`_policy`），而不是得出 True/False 判定。装配与 pin 属于 **T11**。
"""


from dataclasses import dataclass

from pydantic import ValidationError

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import ObjectType, PredicateName
from anthill.contracts.errors import ContractViolation, InvalidClaim
from anthill.verification.args import EqualsArgs, ExistsArgs, PolicyEvaluatesToArgs
from anthill.verification.checkers.policy import FRR_PREFIX_MODEL
from anthill.verification.objects import ObjectSchemaRegistry
from anthill.verification.semantics import SemanticModelDescriptor


@dataclass(frozen=True)
class PredicateSpec:
    """Schema and dispatch identifier for a predicate."""

    name: PredicateName
    subject_types: frozenset[ObjectType]
    args_model: type[StrictModel]
    checker_id: str
    semantic_model: SemanticModelDescriptor | None = None


class PredicateRegistry:
    def __init__(self, objects: ObjectSchemaRegistry | None = None) -> None:
        self._specs: dict[PredicateName, PredicateSpec] = {}
        self._objects = objects if objects is not None else ObjectSchemaRegistry()

    def register(self, spec: PredicateSpec) -> None:
        if spec.name in self._specs:
            raise ContractViolation(f"duplicate predicate: {spec.name.value}")
        self._specs[spec.name] = spec

    @property
    def specifications(self) -> tuple[PredicateSpec, ...]:
        """Snapshot of registered predicate schemas for planner prompting."""
        return tuple(self._specs.values())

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

        if isinstance(args, PolicyEvaluatesToArgs):
            if args.policy_name != claim.subject.identity.get("policy_name"):
                raise InvalidClaim("policy_name must equal routing policy object identity")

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
            checker_id=FRR_PREFIX_MODEL.evaluator_id,
            semantic_model=FRR_PREFIX_MODEL,
        )
    )
    return registry
