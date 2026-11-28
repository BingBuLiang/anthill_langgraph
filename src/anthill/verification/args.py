r"""谓词参数强类型契约模型集合（L3 Predicate Args Schemas）。

本模块定义了各类原子谓词（Predicate）所允许接受的类型化参数模型 $\mathcal A_\psi$。
由 `PredicateRegistry` 在验证阶段进行严格的 Pydantic 校验，
阻止包含未定义字段、错误格式或非法操作指示的参数进入后续证据解析与 Checker 执行阶段。
"""

from typing import Literal

from pydantic import ConfigDict, Field, TypeAdapter, field_validator

from anthill.contracts.addressing import RoutePrefix
from anthill.contracts.base import StrictModel
from anthill.contracts.claims import ObjectRef
from anthill.verification.objects import VRRP_PRIORITY_MAX, VRRP_PRIORITY_MIN

_POLICY_PREFIX = TypeAdapter(RoutePrefix)


class PredicateArgs(StrictModel):
    r"""所有谓词参数模型的封闭基类。

    采用 `strict=True` 严格模式，禁止传递未声明的参数键（额外字段）。
    """

    model_config = ConfigDict(strict=True)


class ExistsArgs(PredicateArgs):
    r"""存在性谓词（`EXISTS`）的参数模型。

    用于声明存在性检查的选路/匹配范围。例如在 BGP Loc-RIB 中：
    - `"selected"`：仅检查当前被选中的最佳/优选（Best / Active）路由；
    - `"any"`：检查所指视图内是否存在任意匹配项。BGP 入向前集合的成员关系不要求路径已优选。

    Attributes:
        selection: 路径选择筛选模式，默认为 `"selected"`。
    """

    selection: Literal["selected", "any"] = "selected"


class EqualsArgs(PredicateArgs):
    r"""属性等值比较谓词（`EQUALS`）的参数模型。

    用于断言目标网络实体的某项具体运行时状态或显式配置属性等于预期值。
    例如断言 BGP 对等体的 `session_state` 等于 `"Established"`。

    **不变量**
    1. 字段非空且不能为纯空白字符（由正则表达式 `\S` 约束）。
    2. 属性名称与预期值的合法性由 `ObjectSchemaRegistry.validate_attribute_value`
       根据对应对象的属性域进行二次严格裁决。

    Attributes:
        attribute: 目标对象受检属性名称（如 `"session_state"`）。
        expected: 断言期望达到的目标属性值（如 `"Established"`）。
    """

    attribute: str = Field(min_length=1, pattern=r"\S")
    expected: str = Field(min_length=1, pattern=r"\S")


class InSetArgs(PredicateArgs):
    """Test membership in a nonempty set of typed attribute values."""

    attribute: str = Field(min_length=1, pattern=r"\S")
    expected_values: list[str] = Field(min_length=1)


class RelationExistsArgs(PredicateArgs):
    """An explicit binding represented in the relation catalog as policy → peer."""

    relation_type: Literal["ROUTE_MAP_BOUND_TO_PEER"]
    policy: ObjectRef


class CompareArgs(PredicateArgs):
    """Compare a VRRP effective priority with a constant on the same scale."""

    attribute: Literal["effective_priority"]
    op: Literal["LT", "LE", "GT", "GE"]
    value: int = Field(ge=VRRP_PRIORITY_MIN, le=VRRP_PRIORITY_MAX)


class PolicyEvaluatesToArgs(PredicateArgs):
    r"""路由策略求值谓词（`POLICY_EVALUATES_TO`）的参数模型。

    区分两种正式语义：
    - 属性求值模式（`expected_action=None`，默认）：不预设动作猜测，由确定性 Checker
      计算该策略对 `input_prefix` 的有效动作（`policy_action`）和命中规则序列
      （`policy_sequence`）。
    - 断言检验模式（`expected_action="PERMIT" | "DENY"`）：验证有效动作是否等于期望值；
      若实际动作不等于期望值，即使计算成功，`assertion_truth` 仍为 `FALSE`。

    Attributes:
        expected_action: 可选期望动作（`"PERMIT"` 或 `"DENY"`）；省略时执行确定性动作求值。
        input_prefix: 输入的测试前缀，经过 `RoutePrefix` 严格 CIDR 斜杠规范化。
        policy_name: 待检验的目标路由策略名称（如 Route-Map 或 Policy-Statement 标识）。
    """

    expected_action: Literal["PERMIT", "DENY"] | None = None
    input_prefix: str
    policy_name: str = Field(min_length=1, pattern=r"\S")

    @field_validator("input_prefix")
    @classmethod
    def normalize_prefix(cls, value: str) -> str:
        r"""使用 RoutePrefix 适配器强制校验并归一化输入前缀为标准 CIDR 字符串。"""
        return str(_POLICY_PREFIX.validate_python(value))
