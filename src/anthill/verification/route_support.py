r"""单条证据对 `EXISTS(BGP_ROUTE)` 的支撑分类（Single-record support）。

本模块只回答一个**局部**问题：给定一条已进入 Ledger 的 L2 Evidence、一个目标路由身份、
一组谓词参数与一个验证上下文 $\chi$，这条证据是

- 正向见证（Witness）：足以支持“该前缀存在”；
- 负向证明（Absence）：足以支持“该前缀不存在”；
- 两者都不是（None）：不适用，或适用但不足以形成任一方向的证明。

它**不**做四值聚合、**不**生成 Finding、**不**消解正反冲突，也**不**获取新证据。
四值聚合由 `anthill.verification.checkers.core.check_exists` 负责，
证据需求计划由 `anthill.verification.requirements` 复用本函数完成“哪条需求已被满足”的判断。

**形式化定义**

设：

- $e=(\mathrm{eid},\mathrm{oid},\mathrm{cid},k_e,\phi_e,\kappa_e,a_e,\omega_e,
  v_{\mathrm{parse}},v_{\mathrm{model}})$ 为一条 `EvidenceRecord`；
- $\iota=(d,v,\alpha,\theta,\mathrm{prefix})$ 为 `BgpRouteIdentity`；
- $D_\iota=\iota.\mathrm{domain}$ 为**精确路由域**标识
  （编码 device、vrf、afi_safi、table 与前缀，故域相等即身份相等）；
- $a\in\mathcal A_\exists$ 为 `ExistsArgs`；
- $\chi$ 为 `EvaluationContext`；
- $\Pi$ 为本次允许复用的 parser 版本集合（$\Pi=\bot$ 表示不做该维度约束）。

**适用性谓词**

\[
\operatorname{Applicable}(e,\iota,a,\chi,\Pi) \iff
\begin{cases}
a.\mathrm{selection}\in\mathcal C_{\mathrm{sel}}, & (1)\\
\omega_e=\mathrm{OBSERVED\_STATE}, & (2)\\
\kappa_e.\mathrm{domain}=D_\iota, & (3)\\
\phi_e.\mathrm{prefix}=\mathrm{str}(\iota.\mathrm{prefix}), & (4)\\
\phi_e.\mathrm{selection}\ (\text{缺省 }\mathrm{selected})=a.\mathrm{selection}, & (5)\\
\Pi=\bot\ \lor\ v_{\mathrm{parse}}\in\Pi, & (6)\\
\operatorname{Applicability}(e,\chi,\mathrm{cid},D_\iota)=\mathrm{APPLICABLE}. & (7)
\end{cases}
\]

其中 $\mathcal C_{\mathrm{sel}}=\{\mathrm{selected}\}$ 是**当前已声明证明契约**的 selection 集合
（`ROUTE_SELECTION_CONTRACTS`）。

第 (1)～(6) 条回答“这条证据谈的是不是同一个命题”，
第 (7) 条回答“它是否属于同一个 Case、同一个主体、同一个目标时间与同一组配置/状态 Epoch，
并且语义模型版本与 $\chi$ 兼容”。两类过滤的语义不可互换：
前者是**命题对齐**，后者是**版本/时空适用性**（设计文档 3.3、3.6）。

**支撑函数**

\[
\sigma(e,\iota,a,\chi,\Pi)=
\begin{cases}
+1, & \operatorname{Applicable}\ \land\ \phi_e.\mathrm{present}=\mathrm{True},\\
-1, & \operatorname{Applicable}\ \land\ \phi_e.\mathrm{present}=\mathrm{False}
       \ \land\ \operatorname{CanProveAbsence}(\kappa_e,D_\iota),\\
\bot, & \text{otherwise}.
\end{cases}
\]

| $\sigma$ | 本函数返回值 | 含义 |
| --- | --- | --- |
| $+1$ | `True` | 可信正向见证，可支持 `predicate_truth = TRUE` |
| $-1$ | `False` | 可信负向缺失证明，可支持 `predicate_truth = FALSE` |
| $\bot$ | `None` | 不适用，或适用但方向不足，二者都不得参与聚合 |

**正负证明的不对称（设计文档 3.4、4.4）**

| 观测情况 | `present` | 正向结论 | 负向结论 |
| --- | --- | --- | --- |
| `PARTIAL`，明确发现目标前缀 | `True` | 可支持 TRUE | — |
| `PARTIAL`，未发现目标前缀 | `False` | — | 只能 UNKNOWN |
| `COMPLETE + CLOSED_WORLD`，确认无匹配 | `False` | — | 可支持 FALSE |
| 完整性或闭域任一不成立 | `False` | — | 只能 UNKNOWN |

即：**存在性命题有单个见证即可为真，而“没看到”只有闭域完全覆盖才能为假。**
因此 $\mathrm{present}=\mathrm{False}$ 单独**不构成**负向证明，
必须叠加 `can_prove_absence` 的 Coverage 契约；反过来，$\mathrm{present}=\mathrm{True}$
不要求 `COMPLETE`，因为部分覆盖中的一条匹配记录已经是“存在”的充分见证。

**特别不能混同的事**

- 本函数返回 `None` 表示“这条证据不参与本次聚合”，**不是**“命题为假”，
  也**不是**“命题未知”。`UNKNOWN` 是四条证据之上的聚合结果，不是单条证据的属性。
- `None` 混装了两类语义完全不同的情况：**不适用**（应归入 $R_{\mathrm{excl}}$）
  与**适用但方向不足**（应归入缺口，并成为 `UNKNOWN` 的具体原因）。
  当前实现未区分二者，调用方也无法区分。
- $\sigma=+1$ 与 $\sigma=-1$ 是**基础谓词**方向的依据，不是对最终断言的“赞成/反对票”。
  对否定式 Claim（例如 `NOT EXISTS`），$\sigma=-1$ 反而支持断言为 `TRUE`；
  该叠加由 `assertion_truth()` 统一完成，本模块**不**处理断言极性。
- `coverage.domain` 相等不等于 Coverage 充分：域对齐只保证“谈的是同一张表、同一前缀”，
  完整性/闭域语义仍须由 `can_prove_absence` 单独判定。
- `fact.present` 必须是结构化布尔值。`0`、`"false"`、`"no"` 等都不会被本函数采信
  （`present is True` / `present is False` 严格比较），从而避免把未规范化的
  解析产物当成可信事实。

**当前实现边界**

本模块**已实现**：

- 精确前缀、单表（`loc_rib`）、单 selection 契约（`selected`）的对齐；
- Case / 主体键 / 目标时间 / 配置 Epoch / 状态 Epoch / 语义模型版本的适用性过滤；
- 正向见证与“完全覆盖 + 闭域”负向证明的区分。

本模块**未实现**（须由上游或后续扩展补齐）：

- 分页、截断、多前缀或前缀范围查询的证据复用（只支持精确前缀域）；
- “整表扫描 + 精确前缀匹配”类证据的域归一化：
  $\kappa_e.\mathrm{domain}$ 必须是**本前缀专属域**，宽域证据一律视为不适用；
- 观测执行状态复核：$\omega_e=\mathrm{OBSERVED\_STATE}$ 是“该证据来自一次成功观测”的代理判据，
  真正的 `SUCCEEDED` 判定由 L2 解释器把关（失败/阻塞的观测不会产出 `EvidenceRecord`），
  本模块不重复检查 `ObservationRecord`；
- Lineage 去重：同一 `observation_id` 派生的多条记录会各自独立计权，
  交叉印证的独立性判断留给 L4；
- 排除原因记录：返回 `None` 时不携带“为什么被排除”的结构化理由。
"""

from collections.abc import Set

from anthill.contracts.enums import EvidenceOrigin
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord
from anthill.evidence.applicability import EvidenceApplicability, assess_applicability
from anthill.evidence.coverage import can_prove_absence
from anthill.verification.args import ExistsArgs
from anthill.verification.objects import BgpRouteIdentity

# 当前**已定义证明契约**的路由选取语义集合（设计文档 4.4 的 $\mathcal C_{\mathrm{sel}}$）。
#
# 只有 `selected` 具备明确的证据语义：一条“被选中的路由”记录既能证明存在，
# 也能在闭域完全覆盖下证明不存在。`ExistsArgs.selection` 还允许 `"any"`
# （任意候选路径），但“任意候选路径为空”尚未定义负向证明契约，
# 因此 `any` 不属于本集合：一旦 selection 不在集合内，本模块对所有记录一律返回 `None`，
# 由 Checker 给出 `UNKNOWN` 并附明确原因，而不是把 `selected` 语义下的证据
# 借用于 `any`，也不是把 `any` 的空结果当作“不存在”。
ROUTE_SELECTION_CONTRACTS = frozenset({"selected"})


def route_support(
    record: EvidenceRecord,
    subject: BgpRouteIdentity,
    args: ExistsArgs,
    evaluation: EvaluationContext,
    *,
    case_id: str,
    parser_versions: Set[str] | None,
) -> bool | None:
    r"""把一条受信 L2 记录分类为正向见证、负向缺失证明，或“不参与本次判定”。

    **语义**

    先做**命题对齐**（selection、来源、域、前缀、选取语义）与
    **适用性过滤**（Case、主体、目标时间、Epoch、parser/model 版本），
    只有全部通过才允许该记录参与判定；随后按 `fact.present` 与
    Coverage 契约给出方向：

    - `True`：可信正向见证，单条匹配记录即可（`PARTIAL` 覆盖亦可）；
    - `False`：可信负向证明，必须是“确认无匹配”**且**满足
      `COMPLETE + CLOSED_WORLD` 的闭域完全覆盖；
    - `None`：不适用，或适用但方向不足；调用方不得据此推出任何真值。

    **不变量**

    1. **不适用即静默**：任一过滤条件不满足都返回 `None`，
       不抛异常、不降级成 `False`。跨 Case、跨 VRF、跨表、跨 Epoch、
       非白名单 parser 的证据只能被排除，不能被“就近解释”。
    2. **负向证明必须双重成立**：
       $\phi_e.\mathrm{present}=\mathrm{False}$ 与
       $\operatorname{CanProveAbsence}(\kappa_e,D_\iota)$ 缺一不可。
       Coverage/Capability 只是负向证明的**必要条件**，不是充分条件。
    3. **正向见证不要求完全覆盖**：存在性命题的证明方向不对称，
       部分覆盖中发现目标对象已足以支持 TRUE。
    4. **本函数是纯判定**：不读取外部状态、不写入 Ledger、不产生 Finding、
       不修改入参，可重复调用且结果稳定。
    5. **单条证据不决定真值**：多条记录的分类结果如何聚合（含正反冲突）
       不在本函数职责内。

    Args:
        record: 待分类的 L2 证据记录 $e$；必须已由 Ledger 收敛为受控不可变记录。
        subject: 已通过 Object Schema 校验的目标路由身份 $\iota$；
            其 `domain` 同时用作适用性检查的主体键。
        args: 已通过 Pydantic 严格校验的 `EXISTS` 参数 $a$，
            其中 `selection` 决定所依据的证明契约。
        evaluation: 本次验证上下文 $\chi$，含目标时间、配置/状态 Epoch
            与要求的语义模型版本。
        case_id: 当前诊断 Case 标识，用于拒绝跨 Case 的证据复用。
        parser_versions: 允许复用的 parser 版本集合 $\Pi$。
            **三种取值语义互不等价**（T03 已统一）：
            `None` = 调用方**显式**声明“不施加该维度约束”；
            `frozenset()` / `set()` = 已确定没有任何版本可用 → **排除全部**（fail closed）；
            `{v1, v2}` = 只允许这些版本。
            禁止用容器真假值在两者之间转换：`parsers or None` 会把空集悄悄
            升级成无约束，从而让不兼容版本的证据参与判定。

    Returns:
        `True`（$\sigma=+1$）、`False`（$\sigma=-1$）或 `None`（$\bot$）。

    Notes:
        返回 `bool | None` 把“不适用”与“适用但证据不足”压缩成同一个 `None`。
        这在聚合层是安全的（两者都不产生真值），但会损失可解释性：
        Checker 无法区分“这条证据被版本/域排除”与“这条证据查了但没查全”。
        若后续需要精确的 `unresolved_reason` 与 $\Delta_{\mathrm{req}}$，
        应把返回值升级为四值枚举（正向 / 负向 / 方向不足 / 不适用）。

        `parser_versions=None` 与 `check_exists` 的 `parser_versions: Set[str]`
        （非可选）在类型上不同，但语义已经统一为“空集 = 排除全部”：
        `None` 只保留给**显式**选择不加约束的调用方，而
        `anthill.verification.requirements` 已改为直接传自己算出的集合
        （见 T03），不再经过 `parsers or None` 的真假值转换。
        因此“没有已注册解析器”不会被降级成“任何解析器都行”。
    """
    # 目标精确路由域：编码 device/vrf/afi_safi/table/prefix，域相等即身份相等。
    domain = subject.domain

    if (
        # (1) 命题对齐：只有具备证明契约的 selection 才能参与判定。
        #     例如 selection="any" 目前没有负向契约，整体返回 None（→ UNKNOWN）。
        args.selection not in ROUTE_SELECTION_CONTRACTS
        # (2) 来源对齐：只有运行状态观测可以裁决 Loc-RIB 事实。
        #     EXPLICIT_CONFIG（配置中有该前缀）与 DEFAULT/INTENT 推导都不能
        #     证明“表里存在该路由”，也不能证明“表里没有”。
        or record.origin is not EvidenceOrigin.OBSERVED_STATE
        # (3) 域对齐：避免跨 VRF、跨地址族、跨 RIB 阶段（如 adj_rib_in）复用。
        #     此处与 can_prove_absence 内部的域检查重复，属于纵深防御：
        #     正向见证分支不经过 can_prove_absence，仍需此行拦截跨域证据。
        or record.coverage.domain != domain
        # (4) 前缀对齐：域相同并不免除对事实载荷的核对，防止域与 fact 错配的记录。
        or record.fact.get("prefix") != str(subject.prefix)
        # (5) 选取语义对齐：早期 L2 记录产生于 selected-only 响应契约，
        #     缺失该键时按 "selected" 解释；若显式给出 other selection 则拒绝。
        #     这是一个**向后兼容假设**，不应推广为“缺失即默认正确”。
        # Older L2 records were emitted under the selected-only response contract.
        or record.fact.get("selection", "selected") != args.selection
        # (6) parser 白名单：解析器语义不兼容的记录不得复用。
        #     None 表示本次不施加该约束（空集则会排除全部）。
        or (parser_versions is not None and record.parser_version not in parser_versions)
        # (7) 时空与语义版本适用性：Case、主体键、目标时间、配置/状态 Epoch、
        #     语义模型版本必须兼容。UNKNOWN（任一版本未声明）同样不予采纳，
        #     因为“未声明”不等于“与任意版本兼容”。
        or assess_applicability(record, evaluation, case_id=case_id, subject_key=domain)
        is not EvidenceApplicability.APPLICABLE
    ):
        return None

    # 以下分支只在记录完全适用时执行：命题对齐与版本适用性均已通过。
    present = record.fact.get("present")
    if present is True:
        # 正向见证：单条明确匹配即足以支持存在性，允许 PARTIAL 覆盖。
        return True
    if present is False and can_prove_absence(record.coverage, domain):
        # 负向证明：必须同时满足“确认无匹配”与“完全覆盖 + 闭域语义”。
        # 仅 present=False 而未满足闭域契约时，只能说明“没查到”，不得推出不存在。
        return False
    # 其余情况：记录适用，但对任一方向都不足（如 PARTIAL 覆盖下的空结果）。
    # 调用方应把它计入缺口，而不是计入排除，也不得据此形成 FALSE。
    return None
