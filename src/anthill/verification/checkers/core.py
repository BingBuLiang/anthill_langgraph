r"""基于受信、适用证据的 Core 谓词 Checker（L3 Checker Catalog，$\mathcal K_{chk}$）。

本模块实现设计文档 4.5 节 Verifier 的**第五步（Checker Evaluation）**：
把一组已经过 L2 解释、并由 Ledger 收敛的证据，转换为单个原子谓词的可信局部判定。

**为什么 Checker 不能自己取数**

Checker 只消费 `EvidenceBundle` 中既有记录，不通过设备网关发起新查询。
新的网络观测必须走 Verifier Subagent 与 Gateway（设计文档 4.6）。
这条边界保证 Checker 是**纯函数式判定**：同样的证据与上下文必然给出同样的结果，
从而使 Finding 可复现、可审计、可回归测试。

**为什么不能直接写成 `if found: TRUE else: FALSE`**

“没查到”只有在**完全覆盖 + 闭域语义 + 适用版本**同时成立时才等价于“不存在”。
把缺失直接映射为 `FALSE`，就是把网络设备的分页、权限、解析缺陷
静默转写成一条确定的事实断言，是本章要防的核心错误。
本模块因此区分**正向见证**与**负向缺失证明**两条不对称路径，
并在两者都不成立时返回带原因的 `UNKNOWN`，而不是猜测。

**当前实现范围**

- `EXISTS`（目标：BGP Loc-RIB 精确前缀存在性），只支持
  `ROUTE_SELECTION_CONTRACTS` 声明的 selection 语义；
- `EQUALS`（目标：BGP Peer 的 `session_state`），本轮只覆盖单对象属性型谓词，
  只有 `PEER_EQUALS_ATTRIBUTES` 里的属性可裁决。

其余谓词（`POLICY_EVALUATES_TO` 等）由后续 Checker 实现。

**两种谓词的证明结构不同，不能互相套用**

`EXISTS` 的负向证明是“完全覆盖 + 闭域下确认缺失”；`EQUALS` 的负向证明是
“可信观测到另一个取值”。把后者写成前者会要求一次根本不必要的全表枚举；
把前者写成后者则会把“没查到”误判成“不存在”。`check_equals` 因此不调用
`can_prove_absence`，也不接受任何闭域参数。
"""

from collections.abc import Set
from dataclasses import dataclass

from anthill.contracts.enums import AssertionPolarity, TruthValue
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord
from anthill.evidence.applicability import EvidenceApplicability, assess_joint_applicability
from anthill.verification.args import EqualsArgs, ExistsArgs
from anthill.verification.facts import PEER_EQUALS_ATTRIBUTES
from anthill.verification.objects import BgpPeerIdentity, BgpRouteIdentity
from anthill.verification.peer_support import PeerAttributeSupport, read_peer_attribute
from anthill.verification.route_support import ROUTE_SELECTION_CONTRACTS, route_support
from anthill.verification.truth import assertion_truth, truth_from_support


@dataclass(frozen=True, slots=True)
class EvidenceBundle:
    r"""一次 Checker 调用可用的证据集合（$R\subseteq\mathcal E_t$ 的受控切片）。

    **形式化定义**

    设 $\mathcal I_E$ 为 Evidence 标识符空间，$\mathcal I_C$ 为 Case 标识符空间，
    $\mathcal P_{\mathrm{fin}}(\cdot)$ 表示有限子集，则

    \[
    B=(c,R)\in\mathcal I_C\times\mathcal P_{\mathrm{fin}}(\mathcal E_t),
    \]

    其中：

    - $c$ 是本次判定所属的 Case 身份；
    - $R$ 是调用时刻**已经**被 Ledger 接受、且被认为与本次检查相关的证据记录集合。

    **不变量与语义**

    1. **切片而不是全库**：$R$ 是调用方按 Case、主体与相关性筛出的切片，
       不是证据库全量。切片的取舍由 Runtime/Evidence Preparation 负责，
       不属于 Checker 的判定语义。
    2. **成员仍须逐一过滤**：进入 $R$ 只表示“被考虑”，
       不表示“适用”。是否真正参与判定由 `route_support` 的
       命题对齐与版本适用性检查逐条裁决。
    3. **不可变**：`frozen=True` 保证 Checker 不会回写证据集合；
       判定过程只读，不产生新 Evidence。
    4. **Case 一致性的实际校验点在别处**：本对象只携带 `case_id`，
       跨 Case 记录的拒绝由 `assess_applicability` 用该值完成，
       本对象自身不做集合级校验。

    **特别不能混同的事**

    - `EvidenceBundle` 不是 `VerificationFinding`：前者是输入材料，后者是判定结果。
    - `records` 非空不代表证据充分；空也不代表“系统中没有证据”，
      只代表本次调用没有可考虑的材料。
    - `case_id` 不是 `claim_id`，也不是 `finding_id`；
      一个 Case 可以包含多个 Claim 与多份 Finding。

    Attributes:
        case_id: 本次判定所属的诊断 Case 身份 $c$，必须非空。
        records: 可考虑的证据记录切片 $R$；默认空元组。
    """

    case_id: str
    records: tuple[EvidenceRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class ExistsCheckResult:
    r"""`EXISTS` 谓词的单次判定结果（`VerificationFinding` 的 Checker 侧投影）。

    **形式化定义**

    设 $\mathbb T$ 为四值真值空间，$\mathcal I_E$ 为 Evidence 标识符空间，
    $\mathcal R$ 为原因描述空间，则一次判定是六元组

    \[
    r=(v_{pred},v_{assert},R_{pos},R_{neg},R_{excl},r)
    \in
    \mathbb T^{2}
    \times\mathcal P_{\mathrm{fin}}(\mathcal I_E)^{3}
    \times(\mathcal R\cup\{\bot\}),
    \]

    其中：

    - $v_{pred}$ 是**基础谓词** `EXISTS` 的真值；
    - $v_{assert}$ 是叠加 Claim 断言极性后的完整断言真值；
    - $R_{pos}$ 是支持 $v_{pred}=\mathrm{TRUE}$ 的见证引用；
    - $R_{neg}$ 是支持 $v_{pred}=\mathrm{FALSE}$ 的缺失证明引用；
    - $R_{excl}$ 是进入本次切片但未被采纳的证据引用；
    - $r$ 是 `UNKNOWN` 或冲突未消解时的原因。

    **真值聚合**

    \[
    v_{pred}=
    \begin{cases}
    \mathrm{TRUE}, & R_{pos}\neq\varnothing\ \land\ R_{neg}=\varnothing,\\
    \mathrm{FALSE}, & R_{pos}=\varnothing\ \land\ R_{neg}\neq\varnothing,\\
    \mathrm{UNKNOWN}, & R_{pos}=R_{neg}=\varnothing,\\
    \mathrm{INCONSISTENT}, & R_{pos}\neq\varnothing\ \land\ R_{neg}\neq\varnothing.
    \end{cases}
    \]

    完整断言真值按极性叠加：

    \[
    v_{assert}=
    \begin{cases}
    v_{pred}, & \epsilon=\mathrm{POSITIVE},\\
    \operatorname{Negate}(v_{pred}), & \epsilon=\mathrm{NEGATIVE}.
    \end{cases}
    \]

    **与 `VerificationFinding` 的字段对应**

    | Finding 字段 | 本对象字段 | 状态 |
    | --- | --- | --- |
    | `claim_id` | — | **缺失**，由调用方在组装 Finding 时补齐 |
    | `evaluation` | — | **缺失**，`chi` 由调用方持有 |
    | `predicate_truth` | `predicate_truth` | 有 |
    | `assertion_truth` | `assertion_truth` | 有 |
    | `evidence_refs` $R_{ev}$ | — | **缺失**，本对象只记录有方向语义的依据 |
    | `positive_evidence_refs` | `positive_evidence_refs` | 有 |
    | `negative_evidence_refs` | `negative_evidence_refs` | 有 |
    | `excluded_evidence_refs` | `excluded_evidence_refs` | 有（无逐条排除原因） |
    | `missing_requirements` $\Delta_{req}$ | — | **缺失** |
    | `missing_facts` $\Delta_{fact}$ | — | **缺失** |
    | `unresolved_reason` | `unresolved_reason` | 有（仅部分情形有值） |
    | `checker_version` $\mu_{chk}$ | — | **缺失** |

    因此本对象**不是**可直接落库的 Finding：
    它缺少身份、上下文、版本、实际使用集合与缺口分层。
    直接把它当作 Finding 使用，会违反
    `anthill.contracts.findings.VerificationFinding` 声明的
    不变量 1（身份与版本非空）、7（$R_{pos}\subseteq R_{ev}$ 等集合关系）
    与 9（缺口与原因分层）。

    **不变量**

    1. **方向依据互斥**：$R_{pos}$ 与 $R_{neg}$ 不应同时能支持同一方向的
       可信结果——两者同时非空即表示冲突，此时真值为 `INCONSISTENT`。
    2. **排除集合与使用集合分离**：$R_{excl}\cap(R_{pos}\cup R_{neg})=\varnothing$，
       本对象的构造过程保证该关系。
    3. **真值局部性**：$v_{pred}$ 与 $v_{assert}$ 只相对于本次输入证据、
       $\chi$ 与 Checker 版本成立；同一 Claim 在不同 $\chi$ 下的结果不可互相替代。
    4. **`UNKNOWN` 需要原因**：当 $R_{pos}=R_{neg}=\varnothing$ 时，
       `unresolved_reason` 应说明缺的是契约、还是适用证据，还是覆盖不足。
    5. **引用是 ID 而非内容**：三个引用元组都是 Evidence ID，
       空元组只表示“本次没有记录”，不表示“系统里没有证据”。

    **特别不能混同的事**

    - `predicate_truth` 不是 `assertion_truth`。对否定式 Claim，
      基础谓词为 `FALSE` 时断言应为 `TRUE`；两个字段不能合并。
    - `UNKNOWN` 不是 `FALSE`；`INCONSISTENT` 不是 `FALSE`，也不是“低置信度”。
    - `positive_evidence_refs` 与 `negative_evidence_refs` 描述的是
      **基础谓词**方向，不是对最终断言的“赞成票/反对票”。
    - `excluded_evidence_refs` 不是“被证伪的证据”：
      它只表示这些记录没有参与本次判定（大多因为不适用）。
    - `unresolved_reason` 不是新的真值，不能把 `UNKNOWN` 改写成 `FALSE`。

    **当前实现边界**

    - 不携带 `claim_id`、`evaluation`、`checker_version`，
      无法独立构成一份可追溯的 Finding；
    - 不区分 $R_{\mathrm{excl}}$ 中“版本不适用”与“适用但方向不足”两类，
      也没有逐条排除理由；
    - `INCONSISTENT` 时不填充 `unresolved_reason`（冲突来源未记录）；
    - 不保证引用列表去重/规范化以外的集合关系由外部校验。

    Attributes:
        predicate_truth: 基础谓词 `EXISTS` 的真值 $v_{pred}$，不叠加断言极性。
        assertion_truth: 叠加断言极性后的完整断言真值 $v_{assert}$。
        positive_evidence_refs: 支持“存在”的见证引用 $R_{pos}$，已排序、去重。
        negative_evidence_refs: 支持“不存在”的缺失证明引用 $R_{neg}$，已排序、去重。
        excluded_evidence_refs: 进入切片但未参与判定的证据引用 $R_{excl}$，已排序、去重。
        unresolved_reason: `UNKNOWN` 或冲突未消解时的原因 $r$；
            `None` 表示没有记录原因，不证明证据充分。
    """

    predicate_truth: TruthValue
    assertion_truth: TruthValue
    positive_evidence_refs: tuple[str, ...]
    negative_evidence_refs: tuple[str, ...]
    excluded_evidence_refs: tuple[str, ...]
    unresolved_reason: str | None = None


def check_exists(
    subject: BgpRouteIdentity,
    args: ExistsArgs,
    evidence: EvidenceBundle,
    evaluation: EvaluationContext,
    *,
    parser_versions: Set[str],
    polarity: AssertionPolarity = AssertionPolarity.POSITIVE,
) -> ExistsCheckResult:
    r"""判定“目标路由在指定 Loc-RIB 作用域与版本下是否存在”（有界 `EXISTS`）。

    **判定流程**

    1. **逐条分类**（对应 $\operatorname{Pos}$ / $\operatorname{Neg}$ 的计算）：

       \[
       R_{pos}^{(0)}=\{e\in R:\sigma(e)=+1\},\qquad
       R_{neg}^{(0)}=\{e\in R:\sigma(e)=-1\},
       \]

       其中 $\sigma$ 为 `route_support` 的支撑分类：
       命题对齐（域、前缀、selection、来源）与版本适用性（Case、主体、
       目标时间、Epoch、parser/model）全部通过后，才可能进入 $+1$ 或 $-1$。

    2. **冲突消解**（仅在两个方向都有候选时执行）：
       对每对 $(e^{+},e^{-})$ 检查
       $\operatorname{Compatible}(e^{+},e^{-})\in\{\mathrm{YES},\mathrm{NO},\mathrm{UNKNOWN}\}$，
       只保留至少与一条相反依据**处于同一可比较上下文**的记录：

       \[
       R_{pos}=\{e^{+}:\exists e^{-}\in R_{neg}^{(0)},\
       \operatorname{Compatible}(e^{+},e^{-})=\mathrm{YES}\},\quad
       R_{neg}=\{e^{-}:\exists e^{+}\in R_{pos}^{(0)},\
       \operatorname{Compatible}(e^{-},e^{+})=\mathrm{YES}\}.
       \]

       若不存在任何兼容配对，两个集合同时清空并给出原因：
       此时“矛盾”本身无法被证明，系统宁可不判定，也不猜哪一方更新。

    3. **四值聚合**：调用 `truth_from_support` 得到 $v_{pred}$。

    4. **叠加断言极性**：调用 `assertion_truth($v_{pred}$, polarity)` 得到 $v_{assert}$，
       使“基础谓词为假”能够正确地表达“否定式断言成立”。

    **为什么 `INCONSISTENT` 要求“兼容上下文”**

    设计文档 4.5 明确：`INCONSISTENT` 不是“两个回显文字相反就是震荡”。
    不同 Epoch、不同 VRF、不同 RIB 阶段、不同 parser/model 的观察本就不是
    对同一物理瞬态的两次测量，把它们当成互相否定会把
    “修复前后各看了一眼”误报成“网络内部矛盾”。
    因此本实现先做适用性过滤，再做配对兼容性检查，最后才可能给出 `INCONSISTENT`。

    **不变量**

    1. **不越过支持范围**：两个方向都无依据时返回 `UNKNOWN` 而不是 `FALSE`。
    2. **双向独立**：任一方向已满足即可出结果；
       不因另一方向材料未齐而阻塞（设计文档 4.4 的反 Over-Verification 要求）。
    3. **集合分离**：$R_{pos}$、$R_{neg}$、$R_{excl}$ 两两不相交，并集等于输入切片，
       使“哪些材料被考虑过、哪些被采纳”完全可审计。
    4. **纯判定**：不读取外部状态、不写入 Ledger、不发起新查询、不修改入参。
    5. **诚实的未知**：`UNKNOWN` 必须带 `unresolved_reason`，
       且原因区分“没有契约覆盖”与“有契约但没有适用证据”两种情形。

    Args:
        subject: 已通过 Object Schema 校验的目标路由身份 $\iota$；
            其 `domain` 同时作为证据主体键。
        args: 已校验的 `EXISTS` 参数 $a$；
            `selection` 不在 `ROUTE_SELECTION_CONTRACTS` 内时结果必为 `UNKNOWN`。
        evidence: 本次可考虑的证据切片 $B$（Case + 记录集合）。
        evaluation: 本次验证上下文 $\chi$，固定目标时间、Epoch 与语义模型版本。
        parser_versions: 允许复用的 parser 版本白名单 $\Pi$；
            **非可选**，空集表示不许可任何 parser（从而不可能形成任何依据）。
        polarity: 被验证 Claim 的断言极性 $\epsilon$，默认 `POSITIVE`。

    Returns:
        `ExistsCheckResult`，包含基础谓词真值、完整断言真值、
        正/负/排除引用与 `UNKNOWN` 原因。

    Raises:
        本函数不主动抛异常。入参由调用方在 Runtime 的
        Validate/Resolve 阶段完成 Pydantic 校验；
        非法 Schema 属于 `ValidationError`，证据不足属于带原因的 `UNKNOWN`，
        两者不能互相替代（设计文档 4.6）。

    Notes:
        `polarity` 带默认值 `POSITIVE` 是一个**易错点**：
        对断言“路由不存在”的 Claim 若忘记传 `NEGATIVE`，
        基础谓词为 `FALSE` 时会被原样读成“否定式 Claim 不成立”，
        正是设计文档 4.5 第三步警告的翻转错误。
        更稳妥的接口是不给默认值，或直接从 `AtomicClaim.polarity` 读取，
        使极性问题成为契约强制而非调用方记忆负担。

        配对兼容性当前以 `assess_joint_applicability` 实现，默认联合场景是
        `SAME_SUBJECT_SLICE`：同一 Case、同一主体、同一 `observed_at`、同一 parser
        版本、同一 Epoch 才可联合。两次相隔一秒的观测没有共同瞬间依据，
        结果退化为 `UNKNOWN`（而非 `NOT_APPLICABLE`，也不是 `INCONSISTENT`）。
        该保守取向与设计文档“版本兼容性未知时可返回 UNKNOWN”一致，
        但会掩盖真实的高频震荡，属于已知实现边界——要区分二者需要比接入
        快照更细的状态版本标签，不应由 Checker 猜。
    """
    # ---- 第 1 步：逐条分类 ----
    # 只有 route_support 采纳的记录才进入正/负候选集合；其余一律落到 R_excl。
    positive: list[EvidenceRecord] = []
    negative: list[EvidenceRecord] = []
    for record in evidence.records:
        support = route_support(
            record,
            subject,
            args,
            evaluation,
            case_id=evidence.case_id,
            parser_versions=parser_versions,
        )
        if support is not None:
            # support 为 True 表示正向见证，False 表示负向缺失证明。
            (positive if support else negative).append(record)

    positive_refs = {record.evidence_id for record in positive}
    negative_refs = {record.evidence_id for record in negative}
    reason = None

    # ---- 第 2 步：冲突消解（仅当两个方向都有候选时） ----
    if positive and negative:
        # 先清空，再由“可联合”的配对重建：未通过兼容性检查的记录不会因为
        # 恰好与另一方向同时出现而被当作矛盾的一方。
        positive_refs = set()
        negative_refs = set()
        # 配对检查是 O(|R_pos|·|R_neg|)；Route EXIST 场景下每侧通常只有个位数记录。
        for witness in positive:
            for absence in negative:
                if assess_joint_applicability(
                    witness, absence, evaluation=evaluation
                ) is EvidenceApplicability.APPLICABLE:
                    positive_refs.add(witness.evidence_id)
                    negative_refs.add(absence.evidence_id)
        if not positive_refs:
            # 两方向都有候选，但没有一对能在同一可比较上下文中并存：
            # 这不能证明“网络内部矛盾”，只能说明当前无法消解，故返回 UNKNOWN。
            reason = "Opposing route evidence has no jointly applicable context."
    elif not positive and not negative:
        # 两个方向都没有可信依据：必须区分“契约缺失”与“契约存在但证据不足”，
        # 否则调用方无法判断下一步该补注册表还是该补取证。
        if args.selection not in ROUTE_SELECTION_CONTRACTS:
            reason = f"No route evidence contract covers selection={args.selection}."
        else:
            reason = "No applicable route witness or complete closed-world absence proof."

    # ---- 第 3 步：四值聚合 ----
    # R_pos ≠ ∅ 且 R_neg = ∅ → TRUE；反之 FALSE；皆空 UNKNOWN；皆非空 INCONSISTENT。
    predicate = truth_from_support(bool(positive_refs), bool(negative_refs))

    # ---- 第 4 步：叠加断言极性，并计算排除集合 ----
    # 排除集合取补集，保证 R_pos ∪ R_neg ∪ R_excl 与输入切片完全覆盖且两两不相交。
    excluded = {record.evidence_id for record in evidence.records} - positive_refs - negative_refs
    return ExistsCheckResult(
        predicate_truth=predicate,
        # 否定式 Claim 在此处翻转；Checker 不应各自实现 NOT 规则。
        assertion_truth=assertion_truth(predicate, polarity),
        positive_evidence_refs=tuple(sorted(positive_refs)),
        negative_evidence_refs=tuple(sorted(negative_refs)),
        excluded_evidence_refs=tuple(sorted(excluded)),
        unresolved_reason=reason,
    )


@dataclass(frozen=True, slots=True)
class EqualsCheckResult:
    r"""`EQUALS` 谓词的单次判定结果（`VerificationFinding` 的 Checker 侧投影）。

    **只给基础谓词真值，不给断言真值**

    与 `ExistsCheckResult` 不同，本对象**没有** `assertion_truth` 字段：断言极性
    属于 Claim，叠加规则只有一条（`assertion_truth(predicate, polarity)`），
    由 Runtime 统一完成。让 Checker 自己再翻一次，是设计文档 4.5 警告的翻转错误的
    温床——同一份结果被翻两次就回到原点了。

    **正负引用都来自同一类见证**

    | 观测 | `predicate_truth` | `positive_evidence_refs` | `negative_evidence_refs` |
    | --- | --- | --- | --- |
    | 可信观测到属性 = 期望值 | `TRUE` | 该观测 | 空 |
    | 可信观测到属性 = 另一个值 | `FALSE` | 空 | 该观测 |
    | 属性缺失 / 形状不符 | `UNKNOWN` | 空 | 空 |
    | 同一可比较上下文出现两个取值 | `INCONSISTENT` | 等于期望的观测 | 不等于期望的观测 |
    | 不同上下文各观测到一个取值 | `UNKNOWN` | 空 | 空 |

    第 4、5 行的区别是“矛盾”与“无法比较”的区别。不同时间、不同 Epoch、
    不同解析器版本的两次观测不是对同一瞬态的两次测量，把它们判成
    `INCONSISTENT` 会把“修复前后各看了一眼”误报成网络自相矛盾。

    **特别不能混同的事**

    - `FALSE` 在这里来自**显式属性不等**，不是“没观察到”。后者只能是 `UNKNOWN`。
    - `FALSE` 不需要 `CLOSED_WORLD`：`session_state=Active` 已经足以反驳
      `session_state=Established`，无需证明其它邻居是否存在。
    - `excluded_evidence_refs` 包含“不适用”和“适用但两个取值无法联合”的记录；
      后者的原因写在 `unresolved_reason` 里，不能把它读成“这些证据被证伪了”。

    Attributes:
        predicate_truth: 基础谓词真值，不叠加断言极性。
        positive_evidence_refs: 支持“属性等于期望值”的观测引用，已排序、去重。
        negative_evidence_refs: 支持“属性不等于期望值”的观测引用，已排序、去重。
        excluded_evidence_refs: 进入切片但未参与本次判定的证据引用，已排序、去重。
        unresolved_reason: `UNKNOWN` 或冲突未消解时的原因；`None` 不证明证据充分。
    """

    predicate_truth: TruthValue
    positive_evidence_refs: tuple[str, ...]
    negative_evidence_refs: tuple[str, ...]
    excluded_evidence_refs: tuple[str, ...]
    unresolved_reason: str | None = None


def check_equals(
    subject: BgpPeerIdentity,
    args: EqualsArgs,
    evidence: EvidenceBundle,
    evaluation: EvaluationContext,
    *,
    parser_versions: Set[str],
) -> EqualsCheckResult:
    r"""判定“目标 Peer 的指定属性是否等于期望值”（单对象属性型谓词）。

    **证明义务（与 `EXISTS` 不同）**

    正向见证：存在一条可信、适用的观测给出 $a(x)=v$。
    负向见证：存在一条可信、适用的观测给出 $a(x)=v'\ne v$。

    两者都不需要枚举对象集合，也不调用 `can_prove_absence`。反过来说：
    没读到属性、读到空对象、读取失败，**全部**只能是 `UNKNOWN`——
    “不知道”不是“不等于”，更不是“对象不存在”。

    **判定流程**

    1. 属性必须在本轮属性契约内（`PEER_EQUALS_ATTRIBUTES`），否则 `UNKNOWN`
       并说明缺的是契约而不是证据；
    2. 逐条调用 `read_peer_attribute`，分成「已观测」「适用但属性缺失」「不适用」；
    3. 没有任何已观测取值时，按“有没有适用证据”给出不同原因；
    4. 只有一个取值时直接比较：相等 `TRUE`，不等 `FALSE`；
    5. 多个取值时先判可比较性：能联合的矛盾才 `INCONSISTENT`，
       不能联合的保持 `UNKNOWN`，不挑“看起来更新”的那条。

    **为什么不需要极性参数**

    断言极性由 Runtime 用 `assertion_truth(predicate, claim.polarity)` 统一叠加。
    本函数只回答基础谓词真假；`NOT EQUALS(...)` 由调用方翻转。

    Args:
        subject: 已校验的 BGP Peer 身份；其 `domain` 同时是证据主体键。
        args: 已通过 `ObjectSchemaRegistry.validate_attribute_value` 归一化的参数。
            `expected` 必须是规范化取值（如 `Established`），本函数不做二次归一。
        evidence: 本次可考虑的证据切片。
        evaluation: 本次验证上下文 $\chi$。
        parser_versions: 允许复用的 parser 版本白名单；空集排除全部。

    Returns:
        `EqualsCheckResult`，含基础谓词真值、正/负/排除引用与未知原因。

    Notes:
        `INCONSISTENT` 的判定沿用 `assess_joint_applicability` 的默认联合场景
        （同一 Case、同一主体、同一 `observed_at`、同一 parser 版本）。
        两次相隔一秒的观测没有共同瞬间依据，因此会退化为 `UNKNOWN`——
        这与“不同时间看到不同状态不算矛盾”的口径一致，也意味着真实的高频震荡
        不会被判成 `INCONSISTENT`。要区分二者，需要状态版本标签比接入快照更细，
        那是 Epoch 语义的后续工作，不应由 Checker 猜。
    """
    if args.attribute not in PEER_EQUALS_ATTRIBUTES:
        return EqualsCheckResult(
            predicate_truth=TruthValue.UNKNOWN,
            positive_evidence_refs=(),
            negative_evidence_refs=(),
            excluded_evidence_refs=tuple(sorted(r.evidence_id for r in evidence.records)),
            unresolved_reason=(
                f"NO_ATTRIBUTE_CONTRACT: EQUALS does not yet evaluate BGP_PEER."
                f"{args.attribute}; only {', '.join(sorted(PEER_EQUALS_ATTRIBUTES))} "
                "has an attribute domain."
            ),
        )

    observed: list[tuple[EvidenceRecord, str]] = []
    unobserved: list[EvidenceRecord] = []
    excluded: set[str] = set()
    for record in evidence.records:
        reading = read_peer_attribute(
            record,
            subject,
            args.attribute,
            evaluation,
            case_id=evidence.case_id,
            parser_versions=parser_versions,
        )
        if reading.support is PeerAttributeSupport.OBSERVED and reading.value is not None:
            observed.append((record, reading.value))
        elif reading.support is PeerAttributeSupport.ATTRIBUTE_UNOBSERVED:
            unobserved.append(record)
        else:
            excluded.add(record.evidence_id)

    if not observed:
        if not evidence.records:
            reason = "No applicable peer session evidence for this peer scope."
        elif unobserved:
            reason = (
                f"Applicable peer evidence does not observe {args.attribute}; "
                "a missing attribute is not an inequality."
            )
        else:
            reason = "No applicable peer session evidence for this exact peer and evaluation."
        return EqualsCheckResult(
            predicate_truth=TruthValue.UNKNOWN,
            positive_evidence_refs=(),
            negative_evidence_refs=(),
            excluded_evidence_refs=tuple(sorted({r.evidence_id for r in evidence.records})),
            unresolved_reason=reason,
        )

    values = {value for _, value in observed}
    if len(values) > 1:
        # 只有在同一可比较上下文里出现两个取值时，才是真正的“证据矛盾”。
        conflicting = any(
            left_value != right_value
            and assess_joint_applicability(
                left, right, evaluation=evaluation
            ) is EvidenceApplicability.APPLICABLE
            for index, (left, left_value) in enumerate(observed)
            for right, right_value in observed[index + 1 :]
        )
        if conflicting:
            return EqualsCheckResult(
                predicate_truth=TruthValue.INCONSISTENT,
                positive_evidence_refs=tuple(
                    sorted({r.evidence_id for r, value in observed if value == args.expected})
                ),
                negative_evidence_refs=tuple(
                    sorted({r.evidence_id for r, value in observed if value != args.expected})
                ),
                excluded_evidence_refs=tuple(sorted(excluded)),
                unresolved_reason=None,
            )
        # 不同时间/不同上下文各看到一个取值：不挑一个当结论，也不判矛盾。
        return EqualsCheckResult(
            predicate_truth=TruthValue.UNKNOWN,
            positive_evidence_refs=(),
            negative_evidence_refs=(),
            excluded_evidence_refs=tuple(sorted(excluded | {r.evidence_id for r, _ in observed})),
            unresolved_reason=(
                f"Observed {args.attribute} values {', '.join(sorted(values))} come from "
                "contexts that cannot be compared; refusing to pick one."
            ),
        )

    (value,) = values
    matches = value == args.expected
    observed_refs = tuple(sorted({record.evidence_id for record, _ in observed}))
    return EqualsCheckResult(
        predicate_truth=TruthValue.TRUE if matches else TruthValue.FALSE,
        positive_evidence_refs=observed_refs if matches else (),
        negative_evidence_refs=() if matches else observed_refs,
        excluded_evidence_refs=tuple(sorted(excluded)),
        unresolved_reason=None,
    )
