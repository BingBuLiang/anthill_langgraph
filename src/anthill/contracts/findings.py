from typing import Literal

from pydantic import Field

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import TruthValue
from anthill.contracts.evidence import EvaluationContext


class VerificationFinding(StrictModel):
    r"""Checker 对某个 Atomic Claim 在指定上下文下产生的可信局部判定记录。

    **形式化定义**

    设：

    - $\Sigma$ 为字符串空间；
    - $\mathcal I_F,\mathcal I_C,\mathcal I_E\subseteq\Sigma^{+}$
      分别为 Finding、Claim 与 Evidence 的标识符空间；
    - $\mathcal X$ 为 EvaluationContext 空间；
    - $\mathbb T=\{\mathrm{TRUE},\mathrm{FALSE},\mathrm{UNKNOWN},
      \mathrm{INCONSISTENT}\}$ 为四值真值空间；
    - $\mathcal R\subseteq\Sigma^{+}$ 为需求、事实与原因描述空间；
    - $\mathcal V\subseteq\Sigma^{+}$ 为 Checker 版本空间；
    - $\mathcal P_{\mathrm{fin}}(\cdot)$ 表示有限子集；
    - $\bot$ 表示“没有记录原因”。

    一个 Verification Finding 是十三元组

    \[
    f=(\mathrm{fid},\mathrm{cid},\chi,
    v_{pred},v_{assert},
    R_{ev},R_{pos},R_{neg},R_{excl},
    \Delta_{req},\Delta_{fact},r,\mu_{chk})
    \in
    \mathcal I_F
    \times\mathcal I_C
    \times\mathcal X
    \times\mathbb T^{2}
    \times\mathcal P_{\mathrm{fin}}(\mathcal I_E)^{4}
    \times\mathcal P_{\mathrm{fin}}(\mathcal R)^{2}
    \times(\mathcal R\cup\{\bot\})
    \times\mathcal V,
    \]

    其中：

    - $\mathrm{fid}$ 是一次验证结果的身份；
    - $\mathrm{cid}$ 是被验证 Claim 的身份；
    - $\chi$ 是本次检查固定的目标时间、目标版本与语义版本条件；
    - $v_{pred}$ 是基础谓词的真值；
    - $v_{assert}$ 是叠加断言极性后的完整断言真值；
    - $R_{ev}$ 是本次判定实际使用的 Evidence ID 集合；
    - $R_{pos}$ 是支持基础谓词为真的正向依据引用集合；
    - $R_{neg}$ 是支持基础谓词为假的负向依据引用集合；
    - $R_{excl}$ 是经过考虑但被排除的关键 Evidence 引用集合；
    - $\Delta_{req}$ 是未满足的证据需求/证明条件集合；
    - $\Delta_{fact}$ 是仍然缺失的具体事实集合；
    - $r$ 是 `UNKNOWN`、`INCONSISTENT` 或其他结果的未决原因；
    - $\mu_{chk}$ 是实际执行并产生该结果的 Checker 版本。

    设计文档把 Finding 抽象为六元组

    \[
    f_j=(p_i,v_j,E_j,M_j,\nu_j,r_j),
    \]

    本类是该抽象的实现投影：

    | 文档符号/要求 | 含义 | 本类字段 |
    | --- | --- | --- |
    | $p_i$ | 被检查的 Claim | `claim_id` |
    | $v_j$ | 验证真值 | `predicate_truth` + `assertion_truth` |
    | $E_j$ | 依赖的 Evidence | `evidence_refs` + 正/负/排除引用 |
    | $M_j$ | 检查使用的模型或规则版本 | `evaluation.checker_model_version` + `checker_version` |
    | $\nu_j$ | 配置、状态及时间等有效性信息 | `evaluation` |
    | $r_j$ | UNKNOWN、冲突或其他结果的原因 | `unresolved_reason` + 缺口字段 |

    其中 $v_j$ 被进一步拆成基础谓词真值与完整断言真值，
    以避免把“基础谓词为假”误读成“否定式断言被反驳”。

    **符号约定**

    | 符号 | 含义 | 对应字段 |
    | --- | --- | --- |
    | $\mathrm{fid}$ | Finding 身份 | `finding_id` |
    | $\mathrm{cid}$ | 被验证 Claim 的身份 | `claim_id` |
    | $\chi$ | 单次验证上下文 | `evaluation` |
    | $v_{pred}$ | 基础谓词真值 | `predicate_truth` |
    | $v_{assert}$ | 完整断言真值 | `assertion_truth` |
    | $R_{ev}$ | 实际使用的 Evidence ID 集合 | `evidence_refs` |
    | $R_{pos}$ | 正向依据引用集合 | `positive_evidence_refs` |
    | $R_{neg}$ | 负向依据引用集合 | `negative_evidence_refs` |
    | $R_{excl}$ | 被排除的关键 Evidence 引用集合 | `excluded_evidence_refs` |
    | $\Delta_{req}$ | 未满足的证据需求集合 | `missing_requirements` |
    | $\Delta_{fact}$ | 缺失事实集合 | `missing_facts` |
    | $r$ | 未决原因 | `unresolved_reason` |
    | $\mu_{chk}$ | 实际 Checker 版本 | `checker_version` |
    | $\mu_{req}$ | 上下文要求的 Checker/模型版本 | `evaluation.checker_model_version` |
    | $p$ | 被验证的 Atomic Claim | 由 `claim_id` 引用，不在本对象内 |

    **真值语义**

    四值空间为

    \[
    \mathbb T
    =\{\mathrm{TRUE},\mathrm{FALSE},\mathrm{UNKNOWN},\mathrm{INCONSISTENT}\}.
    \]

    基础谓词与完整断言必须分开。设 $\epsilon(p)$ 是被引用 Claim 的断言极性，
    则完整断言真值应满足

    \[
    v_{assert}=
    \begin{cases}
    v_{pred}, & \epsilon(p)=\mathrm{POSITIVE},\\
    \operatorname{Negate}(v_{pred}),
    & \epsilon(p)=\mathrm{NEGATIVE}.
    \end{cases}
    \]

    其中四值否定定义为：

    | $v$ | $\operatorname{Negate}(v)$ |
    | --- | --- |
    | `TRUE` | `FALSE` |
    | `FALSE` | `TRUE` |
    | `UNKNOWN` | `UNKNOWN` |
    | `INCONSISTENT` | `INCONSISTENT` |

    因此，对于否定式 Claim：

    \[
    \epsilon(p)=\mathrm{NEGATIVE}
    \ \land\
    v_{pred}=\mathrm{FALSE}
    \ \Rightarrow\
    v_{assert}=\mathrm{TRUE}.
    \]

    这表示“基础谓词为假”正是否定式断言成立的依据，
    不能读成“否定式 Claim 被反驳”。

    需要注意，$v_{pred}$ 已经包含 `args` 中 `expected_value` 等基础谓词参数的作用；
    $v_{assert}$ 只是在 $v_{pred}$ 之上再叠加 Claim 的断言极性。
    两者不能合并成一个字段，也不能用同一个字段表达两层语义。

    **不变量**

    1. **身份与版本非空**：

        \[
        \mathrm{fid},\mathrm{cid},\mu_{chk}\in\Sigma^{+}.
        \]

    2. **真值取值合法**：

        \[
        v_{pred},v_{assert}\in\mathbb T.
        \]

    3. **极性一致性**：$v_{assert}$ 必须等于根据被引用 Claim 的极性
        对 $v_{pred}$ 做 `Negate` 后的结果。

        这是一个**跨对象不变量**：Finding 只保存 `claim_id`，不保存极性，
        因此当前模型无法在本地强制该关系。Runtime 必须解析 Claim 后校验。

    4. **真值是局部的**：$v_{pred}$ 与 $v_{assert}$ 只相对于
        $\mathrm{cid}$、$\chi$、被引用 Evidence 与 $\mu_{chk}$ 成立。
        同一个 Claim 在不同 $\chi$ 下可以产生不同 Finding，
        旧 Finding 不应被覆盖，而应作为历史记录保留。

    5. **Finding 身份稳定**：一次新的验证应产生新的 $\mathrm{fid}$。
        不得用同一个 `finding_id` 表示不同时间、不同上下文或不同 Checker 的结果。

    6. **Evidence 引用必须可解析且适用**：$R_{ev}$ 中的每个 ID 应能解析到
        受控 Evidence，并且其 Scope、Coverage、版本与 $\chi$ 相容。
        当前模型不检查引用完整性或适用性。

    7. **正负依据是实际使用证据的子集**：

        \[
        R_{pos}\subseteq R_{ev},
        \qquad
        R_{neg}\subseteq R_{ev}.
        \]

        被排除的关键 Evidence 是“考虑过但不用于本次判定”的材料，
        设计上应与实际使用集合分离：

        \[
        R_{excl}\cap R_{ev}=\varnothing.
        \]

        当前模型不强制上述集合关系。

    8. **正负依据对应基础谓词方向**：$R_{pos}$ 支持 $v_{pred}=\mathrm{TRUE}$，
        $R_{neg}$ 支持 $v_{pred}=\mathrm{FALSE}$。因此：

        - 当 $v_{pred}=\mathrm{TRUE}$ 时，可信结果不应同时存在可接受的负向依据；
        - 当 $v_{pred}=\mathrm{FALSE}$ 时，可信结果不应同时存在可接受的正向依据；
        - 当正反依据同时满足各自证明契约时，结果为 `INCONSISTENT`；
        - 当两者都不满足时，结果为 `UNKNOWN`。

        该关系是 Checker 的证明契约语义，当前模型只保存字段，不验证依据内容。

    9. **缺口与原因分层**：

        - $\Delta_{req}$ 记录“还缺哪些证明条件”；
        - $\Delta_{fact}$ 记录“还缺哪些具体事实”；
        - $r$ 记录“为什么最终是 UNKNOWN/INCONSISTENT 或其他结果”。

        当 $v_{pred}$ 或 $v_{assert}$ 为 `UNKNOWN` 时，至少应有一项说明缺口；
        当结果为 `INCONSISTENT` 时，$r$ 应说明冲突来源。
        空列表或空原因只表示“没有记录”，不证明证据充分。

    10. **Checker 版本兼容**：实际版本 $\mu_{chk}$ 应与
        $\mu_{req}$（`evaluation.checker_model_version`）兼容；
        不兼容时该 Finding 不能被当作可信结果。当前模型不强制该关系。

    11. **Finding 不是 Claim，也不是 Evidence**：

        \[
        f\notin\mathcal P_t,
        \qquad
        f\notin\mathcal E_t.
        \]

        Finding 是对 Claim 的一次验证记录；它既不是待判断的命题，
        也不是原始观测或证据片段。

    **特别不能混同的事**

    - `predicate_truth` 不是 `assertion_truth`。对否定式 Claim，
      基础谓词为 `FALSE` 时完整断言应为 `TRUE`，不能反读。
    - 两个真值字段都是四值判定，不是概率、置信度或 LLM 打分。
    - `UNKNOWN` 不是 `FALSE`；`INCONSISTENT` 不是 `FALSE`，也不是“低概率”。
    - `positive_evidence_refs` 与 `negative_evidence_refs` 是**基础谓词**的正反依据，
      不是对最终断言的“赞成票/反对票”。对否定式 Claim，负向依据反而支持断言为 `TRUE`。
    - `evidence_refs` 是实际使用的 Evidence；`positive/negative_evidence_refs`
      是其中有方向语义的依据；`excluded_evidence_refs` 是考虑过但被排除的材料。
    - `missing_requirements` 是证据需求/证明条件，`missing_facts` 是具体事实缺口，
      `unresolved_reason` 是结果原因；三者不能互相替代。
    - `unresolved_reason` 不是新的真值；它不能把 `UNKNOWN` 改写成 `FALSE`。
    - Finding 为 `TRUE` 不表示 Hypothesis 已被 `VERIFIED`，更不表示根因已证明。
      Finding 只承诺一个局部事实判定。
    - Finding 为 `FALSE` 不自动证伪父 Hypothesis；它只说明该具体 Claim 不成立。
    - `evidence_refs`、正负依据与排除引用都是 Evidence ID，不是 Evidence 内容；
      空列表不表示“系统中没有证据”，只表示本次结果没有记录引用。
    - `checker_version` 是实际执行版本，`evaluation.checker_model_version`
      是本次验证要求的版本；两者不能互相替代。
    - `finding_id`、`claim_id`、`evidence_id`、`obligation_id` 是不同身份，
      不能互相冒充。

    **当前实现边界**

    本类只校验字段类型、三个非空字符串、`unresolved_reason` 非空
    （若提供）以及两个真值枚举的取值。以下内容必须由 Verification Runtime、
    Checker、Predicate Registry 与 Evidence Ledger 保证：

    - `claim_id` 是否指向真实存在的 Atomic Claim；
    - 根据 Claim 极性校验 $v_{assert}$ 与 $v_{pred}$ 的关系；
    - 各 Evidence 引用是否存在、是否适用于该 Claim 与 $\chi$；
    - $R_{pos}\subseteq R_{ev}$、$R_{neg}\subseteq R_{ev}$ 与
      $R_{excl}\cap R_{ev}=\varnothing$ 是否成立；
    - 正负依据是否真的满足各自的证明契约；
    - `TRUE` / `FALSE` 是否确有满足证明契约的可信正反依据；
    - `UNKNOWN` / `INCONSISTENT` 是否与 Coverage、版本、正反依据一致；
    - `UNKNOWN` / `INCONSISTENT` 是否记录了足够的 `unresolved_reason`；
    - `missing_requirements`、`missing_facts` 与 `unresolved_reason`
      的内容是否完整、结构化且可追溯；
    - 实际 Checker 版本与 `evaluation.checker_model_version` 是否兼容；
    - `finding_id` 的唯一性与不可变性；
    - 各引用列表的去重和规范化（实现类型是 `list[str]`，不强制集合语义）；
    - 执行时间、正反依据明细、被排除证据的排除理由与完整审计信息；
    - Finding 的当前有效性/失效状态（历史 Finding 保留，但可能不再适用于当前视图）。

    验证执行错误（超时、后端异常、非法 Schema 等）不应被伪造成一个
    `FALSE` Finding；它们应由独立的结构化验证错误或执行结果表达。
    因此，本类只表示“已经形成判定”的结果记录，不表示执行过程本身。

    直接构造一个 `VerificationFinding` 只证明“记录形状合法”，
    不证明该判定已经被可信 Runtime 产生或验证。

    Attributes:
        finding_id: 一次验证结果的身份 $\mathrm{fid}$，必须非空；
            新的验证应分配新的 ID。
        claim_id: 被验证 Atomic Claim 的身份 $\mathrm{cid}$，必须非空；
            不是 Hypothesis ID，也不是 obligation_id。
        evaluation: 本次验证固定的上下文 $\chi$，包含目标时间/版本与语义版本要求。
        predicate_truth: 基础谓词真值 $v_{pred}$；
            不叠加 Claim 的断言极性。
        assertion_truth: 完整断言真值 $v_{assert}$；
            对否定式 Claim 应等于 $\operatorname{Negate}(v_{pred})$。
        evidence_refs: 本次判定实际使用的 Evidence ID 集合 $R_{ev}$；
            只保存引用，不保存证据内容。
        positive_evidence_refs: 支持基础谓词为真的正向依据 $R_{pos}$；
            应是 `evidence_refs` 的子集。
        negative_evidence_refs: 支持基础谓词为假的负向依据 $R_{neg}$；
            应是 `evidence_refs` 的子集。
        excluded_evidence_refs: 经过考虑但被排除的关键 Evidence $R_{excl}$；
            用于审计“为什么没有采用这些材料”。
        missing_requirements: 未满足的证据需求/证明条件 $\Delta_{req}$；
            不是具体事实缺口。
        missing_facts: 仍然缺失的具体事实 $\Delta_{fact}$；
            例如尚未发现的对象身份、未取得的配置项。
        unresolved_reason: 结果为 `UNKNOWN`、`INCONSISTENT` 或其他状态的原因 $r$；
            `None` 表示没有记录原因，不证明证据充分。
        checker_id: 新记录的 Checker 分派身份。
        checker_version: 新记录中实际 Checker 实现版本。旧记录中保存 Checker 身份；
            `checker_identity` 和 `checker_implementation_version` 兼容读取两种记录。
        reason_code: 结构化裁决原因，可用于区分预检和执行阶段的语义缺口。
    """

    finding_id: str = Field(min_length=1)
    claim_id: str = Field(min_length=1)
    evaluation: EvaluationContext
    predicate_truth: TruthValue
    assertion_truth: TruthValue
    evidence_refs: list[str] = Field(default_factory=list)
    positive_evidence_refs: list[str] = Field(default_factory=list)
    negative_evidence_refs: list[str] = Field(default_factory=list)
    excluded_evidence_refs: list[str] = Field(default_factory=list)
    missing_requirements: list[str] = Field(default_factory=list)
    missing_facts: list[str] = Field(default_factory=list)
    unresolved_reason: str | None = Field(default=None, min_length=1)
    reason_code: str | None = Field(default=None, min_length=1)
    evidence_reasons: dict[str, str] = Field(default_factory=dict)
    policy_action: Literal["PERMIT", "DENY"] | None = None
    policy_sequence: int | None = Field(default=None, gt=0)
    checker_id: str | None = Field(default=None, min_length=1)
    checker_version: str = Field(min_length=1)

    @property
    def checker_identity(self) -> str:
        """Legacy Runtime stored the checker ID in checker_version."""
        return self.checker_id or self.checker_version

    @property
    def checker_implementation_version(self) -> str | None:
        return self.checker_version if self.checker_id is not None else None
