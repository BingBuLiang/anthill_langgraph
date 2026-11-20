"""四值真值的基础运算。

本模块只实现 `TruthValue` 的纯函数运算，不涉及证据获取、Coverage 判断、
Checker 版本兼容性或 Finding 生命周期。所有函数都不读取外部状态，
也不产生副作用。
"""

from anthill.contracts.enums import AssertionPolarity, TruthValue


def negate(value: TruthValue) -> TruthValue:
    r"""返回四值真值的逻辑否定。

    **形式化定义**

    设四值真值空间

    \[
    \mathbb T=\{\mathrm{TRUE},\mathrm{FALSE},
    \mathrm{UNKNOWN},\mathrm{INCONSISTENT}\},
    \]

    则本函数实现映射

    \[
    \operatorname{Negate}:\mathbb T\to\mathbb T,
    \qquad
    \operatorname{Negate}(v)=
    \begin{cases}
    \mathrm{FALSE}, & v=\mathrm{TRUE},\\
    \mathrm{TRUE}, & v=\mathrm{FALSE},\\
    \mathrm{UNKNOWN}, & v=\mathrm{UNKNOWN},\\
    \mathrm{INCONSISTENT}, & v=\mathrm{INCONSISTENT}.
    \end{cases}
    \]

    **真值表**

    | $v$ | $\operatorname{Negate}(v)$ |
    | --- | --- |
    | `TRUE` | `FALSE` |
    | `FALSE` | `TRUE` |
    | `UNKNOWN` | `UNKNOWN` |
    | `INCONSISTENT` | `INCONSISTENT` |

    **性质**

    - 对合性：
      $\operatorname{Negate}(\operatorname{Negate}(v))=v$；
    - 它不是经典二值否定：`UNKNOWN` 与 `INCONSISTENT` 在否定下保持不变；
    - 它只变换真值，不改变证据、Coverage、版本或适用上下文。

    Args:
        value: 待否定的四值真值。

    Returns:
        否定后的四值真值。

    Raises:
        KeyError: 当 `value` 不是合法的 `TruthValue` 时。
            Pydantic 枚举通常已在边界处阻止该情况，但本函数不额外捕获。
    """
    # 四值否定真值表：TRUE/FALSE 互换，UNKNOWN/INCONSISTENT 保持不变。
    return {
        TruthValue.TRUE: TruthValue.FALSE,
        TruthValue.FALSE: TruthValue.TRUE,
        TruthValue.UNKNOWN: TruthValue.UNKNOWN,
        TruthValue.INCONSISTENT: TruthValue.INCONSISTENT,
    }[value]


def assertion_truth(predicate_truth: TruthValue, polarity: AssertionPolarity) -> TruthValue:
    r"""按断言极性把基础谓词真值转换为完整断言真值。

    **形式化定义**

    设：

    - $v_{pred}\in\mathbb T$ 为基础谓词真值；
    - $\epsilon\in\{\mathrm{POSITIVE},\mathrm{NEGATIVE}\}$ 为 Claim 的断言极性；
    - $\operatorname{Negate}$ 为四值否定。

    则完整断言真值为

    \[
    \operatorname{Truth}_{assert}(v_{pred},\epsilon)=
    \begin{cases}
    v_{pred}, & \epsilon=\mathrm{POSITIVE},\\
    \operatorname{Negate}(v_{pred}),
    & \epsilon=\mathrm{NEGATIVE}.
    \end{cases}
    \]

    **语义**

    - `POSITIVE`：完整断言与基础谓词同向；
    - `NEGATIVE`：完整断言取基础谓词的反向。

    因此，对于否定式 Claim：

    \[
    \epsilon=\mathrm{NEGATIVE}
    \ \land\
    v_{pred}=\mathrm{FALSE}
    \ \Rightarrow\
    v_{assert}=\mathrm{TRUE}.
    \]

    这表示“基础谓词为假”正是否定式断言成立的依据，
    不能读成“否定式 Claim 被反驳”。

    Args:
        predicate_truth: 基础谓词真值，不叠加 Claim 的断言极性。
        polarity: 被验证 Claim 的断言极性。

    Returns:
        叠加极性后的完整断言真值。

    Notes:
        本函数只做真值变换，不检查：

        - `predicate_truth` 是否由可信 Checker 产生；
        - 证据、Coverage、时间或版本是否适用；
        - 正反依据是否满足证明契约。

        这些约束必须由 Verification Runtime / Checker 保证。
    """
    if polarity is AssertionPolarity.POSITIVE:
        # 正向断言：完整断言真值等于基础谓词真值。
        return predicate_truth
    # 负向断言：在基础谓词真值上叠加四值否定。
    return negate(predicate_truth)


def truth_from_support(positive: bool, negative: bool) -> TruthValue:
    """Map compatible positive and negative support to predicate truth."""
    return {
        (False, False): TruthValue.UNKNOWN,
        (True, False): TruthValue.TRUE,
        (False, True): TruthValue.FALSE,
        (True, True): TruthValue.INCONSISTENT,
    }[positive, negative]
