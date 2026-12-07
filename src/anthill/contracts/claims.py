from collections.abc import Mapping

from pydantic import Field, field_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import ObjectType


class ObjectRef(StrictModel):
    r"""被检查网络对象的类型化引用。

    **形式化定义**

    设：

    - $\mathbb O$ 为对象类型集合（`ObjectType`）；
    - 对每个 $\tau\in\mathbb O$，$K_\tau$ 为 Object Schema Catalog
      为该类型声明的身份键集合；
    - $\Sigma$ 为字符串空间，$\Sigma^{+}$ 为非空字符串集合。

    一个对象引用是二元组

    \[
    x=(\tau,\iota),
    \qquad
    \tau\in\mathbb O,
    \qquad
    \iota:K_\tau\rightharpoonup\Sigma^{+},
    \]

    其中 $\iota$ 是身份键到规范化字符串值的部分映射。本类要求

    \[
    \operatorname{dom}(\iota)\neq\varnothing.
    \]

    当且仅当

    \[
    K_\tau\subseteq\operatorname{dom}(\iota)
    \]

    时，$x$ 是**完整对象引用**，记

    \[
    \operatorname{Ref}(x)=\operatorname{Object}(\tau,\iota),
    \]

    其中 $\operatorname{Object}$ 表示由对象类型与身份映射解析唯一对象的操作。
    规范形式还要求 $\operatorname{dom}(\iota)=K_\tau$：额外的键应属于参数或属性，
    不应混入身份映射。

    否则 $x$ 只是**对象选择器**：它可以描述“要找哪类对象”，
    但不足以作为确定性验证的完整对象身份。

    **符号约定**

    | 符号 | 含义 | 对应字段 |
    | --- | --- | --- |
    | $\tau$ | 对象类型 | `object_type` |
    | $K_\tau$ | 该类型声明的身份键集合 | 由 Object Schema Catalog 定义 |
    | $\iota$ | 身份键到值的部分映射 | `identity` |
    | $\operatorname{dom}(\iota)$ | 已提供的身份键集合 | `identity` 的键集合 |
    | $\operatorname{Object}(\tau,\iota)$ | 由类型与身份映射解析出的对象 | 无独立字段 |
    | $\operatorname{Ref}(x)$ | 完整引用对应的对象，即上一行的解析结果 | 无独立字段 |

    **不变量与语义**

    1. **身份键由对象类型决定**，不能统一强加。例如：

        - `BGP_ROUTE` 的身份键通常包括 `prefix`、`length`、`vrf`、`rd` 等；
        - `VRRP_INSTANCE` 的身份键通常包括 `device`、`interface`、`vrid`。

        具体键集合由 Object Schema Catalog 声明；本类不硬编码。

    2. **身份键与可变属性分离**：$\iota$ 只承载定义“这是哪一个对象”的键，
        不承载可变化的状态或观测属性。把 `operational_state` 等属性写进身份映射，
        会把同一对象的不同状态错误地拆成不同对象。

    3. **不完整身份不得猜测**：若 $K_\tau\not\subseteq\operatorname{dom}(\iota)$，
        应通过 `ObjectSelector` 或对象发现流程补齐，不能由 Agent 任意猜一个主键。
        不完整引用可用于表达发现目标，须经实际材料才能成为已验证的引用。

    4. **引用相等**：

        \[
        x_1=x_2
        \iff
        \tau_1=\tau_2
        \ \land\
        \operatorname{dom}(\iota_1)=\operatorname{dom}(\iota_2)
        \ \land\
        \forall k\in\operatorname{dom}(\iota_1):\
        \iota_1(k)=\iota_2(k).
        \]

        对不完整引用，只有类型相同且已提供键的取值完全一致时才相等；
        这不代表它们指向同一个真实对象。

    5. **字符串规范化**：$\iota$ 的值应使用稳定、可比较的字符串表示；
        大小写、前后缀、数字格式等规范化规则由对象 Schema 规定。
        当前 `dict[str, str]` 不自动做规范化。

    **当前实现边界**

    本类只校验：

    - `object_type` 是合法的 `ObjectType`；
    - `identity` 至少有一个键值对。

    以下约束不由本类强制，必须由 Object Schema Catalog / Runtime 保证：

    - `identity` 的键恰好属于 $K_\tau$；
    - 所有必需身份键齐全；
    - 身份值非空且已规范化；
    - 同一身份不被两个不同对象共享。

    Attributes:
        object_type: 对象类型 $\tau$，决定身份键集合 $K_\tau$。
        identity: 身份键到值的映射 $\iota$；至少包含一个键值对，
            但不保证已经覆盖 $K_\tau$。
    """

    object_type: ObjectType
    identity: dict[str, str] = Field(min_length=1)

    @field_validator("identity", mode="before")
    @classmethod
    def _drop_unset_selectors(cls, value: object) -> object:
        r"""剔除值为 `None` 的身份键。

        可空的身份选择子（例如 `loc_rib` 视图下的 `peer`）在 `model_dump()` 里
        以 `null` 出现。把 `null` 当身份值有两种坏结果：转成字面量 `"None"` 会
        污染 Claim 身份（并让下一次身份校验把它当成一个非法 IP），原样透传会被
        `dict[str, str]` 拒绝。两者都不是调用方的本意——**缺键才表示"这个维度
        没有约束"**，因此这里统一剔除，而不是要求每个调用方各自记得过滤。
        """
        if isinstance(value, Mapping):
            return {key: item for key, item in value.items() if item is not None}
        return value
