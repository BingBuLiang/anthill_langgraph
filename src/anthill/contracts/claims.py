from collections.abc import Mapping
from typing import Any

from pydantic import Field, field_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import AssertionPolarity, ObjectType, PredicateName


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
        不完整引用可用于表达发现目标，但不能用于宣称某个确定性 Finding。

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


class ClaimScope(StrictModel):
    r"""Atomic Claim 的适用域。

    **形式化定义**

    设 $\Sigma$ 为字符串空间，$\bot$ 表示“未指定或未知”。一个 Claim Scope 是四元组

    \[
    \sigma=(d,v,\alpha,\theta)
    \in
    \Sigma^{+}
    \times(\Sigma\cup\{\bot\})^{3},
    \]

    其中：

    - $d$ 是设备标识；
    - $v$ 是 VRF 标识；
    - $\alpha$ 是 AFI/SAFI；
    - $\theta$ 是表种类（如 Loc-RIB、Adj-RIB-In 等）。

    该四元组给出命题的适用域：只有当被检查对象与观测上下文落在 $\sigma$
    指定的范围内时，谓词结果才能用于该 Claim。

    **关键语义：$\bot$ 不是通配符**

    \[
    \sigma(f)=\bot
    \;\not\Rightarrow\;
    \text{字段 }f\text{ 可以匹配任意值}.
    \]

    其中 $\sigma(f)$ 表示 Scope 在维度 $f$ 上的取值。$\bot$ 只表示当前未声明该维度，
    不能把它解释为“所有 VRF”“所有表”或“所有地址族”。对否定式 Claim，
    这一点尤其重要：未声明的范围不能作为“不存在”的证明依据，
    必须结合证据覆盖与闭域条件。

    **Scope 细化关系**

    记 $\sigma_1\sqsubseteq\sigma_2$ 表示 $\sigma_1$ 至少与 $\sigma_2$ 一样具体
    （$\sigma_1$ 细化 $\sigma_2$）：

    \[
    \sigma_1\sqsubseteq\sigma_2
    \iff
    d_1=d_2
    \ \land\
    \forall f\in\{v,\alpha,\theta\}:\
    \sigma_2(f)\neq\bot
    \Rightarrow
    \sigma_1(f)=\sigma_2(f).
    \]

    也就是说，$\sigma_2$ 明确声明的每个维度，$\sigma_1$ 都必须一致；
    $\sigma_1$ 可以补充更多维度，但不能把 $\sigma_2$ 的约束放宽。

    **不变量与语义**

    1. 设备非空：$d\in\Sigma^{+}$。

    2. Scope 是评估上下文，不是对象身份；它回答“在哪个设备/VRF/表里解释命题”，
        而 `ObjectRef` 回答“断言的是哪一个对象”。

    3. Scope 参与 Claim 身份：相同谓词、对象、参数和极性，但 Scope 不同，
        应视为不同 Claim，不能按自然语言相似度合并。

    4. Scope 必须与 `ObjectRef` 的身份信息兼容；若两者对同一设备/VRF/表给出
        不同值，命题非法。当前模型不强制该一致性。

    5. 对否定式 Claim，Scope 不完整时不能仅凭“未观察到”推出 TRUE；
        必须同时满足 CoverageCompleteness 与 NegativeProofStatus 的语义条件。

    **当前实现边界**

    本类只校验 `device` 非空以及可选字段为 `str | None`。以下约束不在模型内：

    - VRF、AFI/SAFI、表种类的合法值域；
    - Scope 与 `ObjectRef` 的一致性；
    - Scope 的规范化与去重；
    - 否定式 Claim 的覆盖/闭域条件。

    Attributes:
        device: 设备标识 $d$，必须非空。
        vrf: VRF 标识 $v$；`None` 表示未指定/未知，不是“所有 VRF”。
        afi_safi: 地址族/子地址族 $\alpha$；`None` 表示未指定/未知。
        table: 表种类 $\theta$；`None` 表示未指定/未知，不是“所有表”。
    """

    device: str = Field(min_length=1)
    vrf: str | None = None
    afi_safi: str | None = None
    table: str | None = None


class AtomicClaim(StrictModel):
    r"""可在明确范围内被确定性检查的原子命题。

    **形式化定义**

    设：

    - $\mathbb P$ 为谓词值空间（`PredicateName`）；
    - $\mathcal X$ 为对象引用空间（`ObjectRef`）；
    - $\mathcal A_\psi$ 为谓词 $\psi$ 的类型化参数空间；
    - $\mathcal S$ 为适用范围空间（`ClaimScope`）；
    - $\mathbb E=\{\mathrm{POSITIVE},\mathrm{NEGATIVE}\}$ 为断言极性空间。

    一个 Atomic Claim 是五元组

    \[
    p=(\psi,x,a,\sigma,\epsilon),
    \qquad
    \psi\in\mathbb P,\
    x\in\mathcal X,\
    a\in\mathcal A_\psi,\
    \sigma\in\mathcal S,\
    \epsilon\in\mathbb E.
    \]

    该表达式与设计文档中的规范化 Atomic Claim 一致。本类是**命题本体**，
    不包含 `claim_id`、Claim 类型、提出者或单次验证上下文；
    这些信息由 Case/Runtime 与 Evaluation Context $\chi$ 分别维护。

    **符号约定**

    | 符号 | 含义 | 对应字段 |
    | --- | --- | --- |
    | $\psi$ | 谓词/算子 | `predicate` |
    | $x$ | 被检查对象引用 | `subject` |
    | $a$ | 谓词参数 | `args` |
    | $\sigma$ | 适用域 | `scope` |
    | $\epsilon$ | 断言极性 | `polarity` |

    **真值语义**

    记基础谓词的真值为

    \[
    v_{\mathrm{predicate}}(p)
    =\operatorname{Truth}_{\mathrm{predicate}}
    (\psi,x,a,\sigma;\mathcal E_t,M_t,\chi)
    \in\mathbb T,
    \]

    其中

    \[
    \mathbb T
    =\{\mathrm{TRUE},\mathrm{FALSE},\mathrm{UNKNOWN},\mathrm{INCONSISTENT}\}.
    \]

    完整断言的真相由极性决定：

    \[
    \operatorname{Truth}_{\mathrm{assertion}}(p)=
    \begin{cases}
    v_{\mathrm{predicate}}(p), & \epsilon=\mathrm{POSITIVE},\\
    \operatorname{Negate}(v_{\mathrm{predicate}}(p)),
    & \epsilon=\mathrm{NEGATIVE}.
    \end{cases}
    \]

    四值否定定义为：

    | $v$ | $\operatorname{Negate}(v)$ |
    | --- | --- |
    | `TRUE` | `FALSE` |
    | `FALSE` | `TRUE` |
    | `UNKNOWN` | `UNKNOWN` |
    | `INCONSISTENT` | `INCONSISTENT` |

    因而：

    \[
    \epsilon=\mathrm{NEGATIVE}
    \ \land\
    v_{\mathrm{predicate}}(p)=\mathrm{FALSE}
    \ \Rightarrow\
    \operatorname{Truth}_{\mathrm{assertion}}(p)=\mathrm{TRUE}.
    \]

    这表示“基础谓词为假”正是否定式断言成立的依据，
    不能反过来读成“否定式 Claim 被反驳”。

    **不变量**

    1. **谓词适用性**：

        \[
        \operatorname{Supports}
        (\psi,\operatorname{type}(x))=\mathrm{true},
        \qquad
        a\in\mathcal A_\psi.
        \]

        Registry 声明某谓词存在，不等于当前对象/参数/环境一定支持该检查。

    2. **对象与范围一致**：$x$ 与 $\sigma$ 对同一设备、VRF、表等维度不得给出矛盾值：

        \[
        \operatorname{Compatible}(x,\sigma)=\mathrm{true}.
        \]

        当前模型不自动检查该条件。

    3. **极性规范化**：否定语义必须通过 $\epsilon=\mathrm{NEGATIVE}$ 表达，
        不应额外构造 `NOT_EXISTS` 之类的谓词。

    4. **命题身份稳定**：

        \[
        p_1\equiv p_2
        \iff
        \psi_1=\psi_2
        \ \land\
        x_1=x_2
        \ \land\
        a_1=a_2
        \ \land\
        \sigma_1=\sigma_2
        \ \land\
        \epsilon_1=\epsilon_2.
        \]

        该五元组是语义去重键；`claim_id` 应在 Case 内稳定标识这个命题，
        但不应把某次检查的时间、模型或证据写进命题身份。单次检查上下文记为

        \[
        \chi=(t^{target},\nu^{target},\mu),
        \]

        其中 $t^{target}$ 是目标时间点或时间窗口，对应设计文档中的
        $\tau^{target}$；此处改用 $t$ 是为了避免与对象类型 $\tau$ 混淆。
        $\nu^{target}$ 是目标配置/状态版本约束，$\mu$ 是 Checker、
        模型与语义版本要求。$\chi$ 不属于 $p$ 的身份。

        但若命题本身明确含有“故障发生前”等历史限定，该时间范围就是命题的
        实质语义，必须进入 $p$ 的身份，而不能只放在 $\chi$ 中。

    5. **Claim 不是 Finding**：记 $\mathcal P_t$ 为当前 Case 的 Claim 集合，
        $f$ 为一次验证结果，则

        \[
        f=\operatorname{Verify}(p,\mathcal E_t,\chi,M_t),
        \qquad
        f\notin\mathcal P_t.
        \]

        同一个 $p$ 可以在不同时间、不同上下文产生多个 Finding；
        Claim 本身不携带永久 TRUE/FALSE。

    6. **Claim 不是 Evidence**：$p$ 是待判断的命题，不是原始观测或证据引用。
        证据只能通过 Finding 与 $p$ 关联。

    7. **参数是类型化数据**：$a$ 的键和值域由谓词 Schema 决定，
        不能承载自由文本推理或未经规范化的对象身份。

    **特别不能混同的事**

    - `polarity` 不是“置信度”，也不是“概率高低”。`NEGATIVE` 表示断言
      “谓词不成立”，不是“该命题更可能为假”。
    - `UNKNOWN` 不是 `FALSE`；`INCONSISTENT` 不是 `FALSE`，也不是“低概率”。
    - `AtomicClaim` 的真值来自 Finding，不来自字段本身。
    - `claim_id`、`predicate_id`、`obligation_id`、`finding_id`、`evidence_id`
      是不同身份，不能互相替代。
    - 如果 `args` 中包含期望值（例如 `expected_value=False`），它参与
      **基础谓词**的真值计算；`polarity` 是**断言层**的否定。两者不能混用。

    **当前实现边界**

    本类只校验字段类型和 `args` 的默认容器。以下内容必须由 Predicate Registry、
    Object Schema、Runtime 与 Checker 保证：

    - 谓词 $\psi$ 是否适用于对象类型 $\tau$；
    - `args` 的键、类型和值域是否符合 $\mathcal A_\psi$；
    - `subject` 身份是否完整；
    - `subject` 与 `scope` 是否兼容；
    - 否定式 Claim 的覆盖、闭域与反证条件；
    - `claim_id` 的稳定分配与去重。

    Attributes:
        predicate: 谓词 $\psi$，声明要检查的语义关系。
        subject: 被检查对象引用 $x$，包含对象类型与身份映射。
        args: 谓词参数 $a$，具体键和值域由谓词 Schema 决定。
        scope: 适用域 $\sigma$，限定设备、VRF、AFI/SAFI 与表种类。
        polarity: 断言极性 $\epsilon$，默认 `POSITIVE`；
            `NEGATIVE` 通过否定基础谓词表达负向断言。
    """

    predicate: PredicateName
    subject: ObjectRef
    args: dict[str, Any] = Field(default_factory=dict)
    scope: ClaimScope
    polarity: AssertionPolarity = AssertionPolarity.POSITIVE
