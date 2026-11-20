"""Scope and version checks for evidence reuse."""

from enum import StrEnum

from anthill.contracts.evidence import EvaluationContext, EvidenceRecord


class EvidenceApplicability(StrEnum):
    r"""证据时效性与版本适用性判定结果（三值逻辑）。

    - `APPLICABLE`：证据严格满足评估上下文的版本、时间与模型契约，可直接用于判定。
    - `NOT_APPLICABLE`：证据在主体、时间点、Epoch 或模型版本上与目标条件发生明确冲突，不可复用。
    - `UNKNOWN`：目标条件或证据记录中存在未声明的 Epoch 或语义版本，无法在数学上证明同步或兼容。
    """

    APPLICABLE = "APPLICABLE"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    UNKNOWN = "UNKNOWN"


def assess_applicability(
    record: EvidenceRecord,
    evaluation: EvaluationContext,
    *,
    case_id: str,
    subject_key: str,
    parser_version: str | None = None,
) -> EvidenceApplicability:
    r"""评估一条历史或当前证据对指定评估上下文（$\chi$）的时效与版本适用性。

    **形式化定义**

    设证据为 $e$、版本锚点为 $a$、验证上下文为 $\chi$：

    \[
    \begin{aligned}
    e &= (\mathrm{eid}, \mathrm{oid}, \mathrm{cid}_e, k_e, \phi, \kappa,
         a, \omega, v_{\mathrm{parse}}, v_{\mathrm{model}}), \\
    a &= (t^{\mathrm{obs}}, \nu^{\mathrm{cfg}}_e, \nu^{\mathrm{state}}_e), \\
    \chi &= (t^{\mathrm{target}}, \nu^{\mathrm{target}}_{\mathrm{cfg}},
             \nu^{\mathrm{target}}_{\mathrm{state}}, \mu).
    \end{aligned}
    \]

    适用性判定函数满足：

    \[
    \operatorname{Applicable}(e, \chi, \mathrm{cid}, k_{\mathrm{subj}}, v_{\mathrm{req}}) =
    \begin{cases}
    \mathrm{NOT\_APPLICABLE},
    & \mathrm{cid}_e \neq \mathrm{cid} \lor k_e \neq k_{\mathrm{subj}}, \\
    \mathrm{NOT\_APPLICABLE},
    & t^{\mathrm{target}} \neq \bot \land t^{\mathrm{obs}} \neq t^{\mathrm{target}}, \\
    \mathrm{NOT\_APPLICABLE},
    & v_{\mathrm{req}} \neq \bot \land v_{\mathrm{parse}} \neq v_{\mathrm{req}}, \\
    \operatorname{CompareVersions}(
      (\nu_e^{\mathrm{cfg}}, \nu_{\mathrm{target}}^{\mathrm{cfg}}),
      (\nu_e^{\mathrm{state}}, \nu_{\mathrm{target}}^{\mathrm{state}}),
      (v_{\mathrm{model}}, \mu)),
    & \text{otherwise}.
    \end{cases}
    \]

    **不变量与关键原则（INV-06）**

    1. **主体与 Case 强绑定**：跨 Case 或主体键不一致的证据绝对不可复用。
    2. **单瞬态目标时间**：若 `evaluation.target_time` 显式指定，则表示对特定物理瞬态的求值，
       此时证据的采集时间必须与之完全一致，否则不适用。
    3. **Epoch 与未知版本三值逻辑**：
       - 若双方均明确给出了 Epoch/版本且不相等，得出确定性不适用（`NOT_APPLICABLE`）；
       - 若任一方的 Epoch 为 `None`（未知），由于系统不能将 `None` 视为通配符，
         判定结果保持未知（`UNKNOWN`），不能冒然采纳；
       - 仅当所有给出的版本维度均明确一致时，才签发 `APPLICABLE`。

    Args:
        record: 待检验的历史或既有证据记录 $e$。
        evaluation: Claim 验证所要求的评估目标上下文 $\chi$。
        case_id: 当前诊断 Case 标识 $\mathrm{cid}$。
        subject_key: 验证所针对的精确主体作用域键 $k_{\mathrm{subj}}$。
        parser_version: 可选要求的解析器版本约束 $v_{\mathrm{req}}$。

    Returns:
        三值适用性结论 `EvidenceApplicability`。
    """
    if record.case_id != case_id or record.subject_key != subject_key:
        return EvidenceApplicability.NOT_APPLICABLE
    if evaluation.target_time is not None and record.version.observed_at != evaluation.target_time:
        return EvidenceApplicability.NOT_APPLICABLE
    if parser_version is not None and record.parser_version != parser_version:
        return EvidenceApplicability.NOT_APPLICABLE

    return _compare_versions(
        (record.version.config_epoch, evaluation.config_epoch),
        (record.version.state_epoch, evaluation.state_epoch),
        (record.semantic_model_version, evaluation.checker_model_version),
    )


def assess_joint_applicability(
    left: EvidenceRecord, right: EvidenceRecord
) -> EvidenceApplicability:
    r"""检查两份针对同一主体的证据是否能够在同一个时间切片内进行联合推理与比较。

    **当前实现语义与设计边界说明**

    设计文档 3.3 与 3.6 节定义了通用联合证据兼容性：

    \[
    \operatorname{Compatible}(e_i, e_j, p, \chi)
    \in \{\mathrm{YES}, \mathrm{NO}, \mathrm{UNKNOWN}\}.
    \]

    本函数的当前实现契约专注于**同一主体（Same-Subject）在同一瞬态时间切片（Single Time Slice）**
    下的两份事实（如同一观测提取的不同片段或同一瞬间的状态切片）的一致性判定：

    1. 必须属于同一 Case、同一主体（`subject_key`）、同一采集物理瞬间
       （`observed_at`）与同一解析器版本。
       若任一维度不满足，立即判定为 `NOT_APPLICABLE`。
    2. 在满足上述单切片条件的前提下，调用 `_compare_versions` 对两者的配置 Epoch、状态 Epoch
       与语义模型版本进行三值兼容性对比。

    > [!NOTE]
    > 对于跨设备（例如 VRRP 双主联合仲裁需要组合 Core_SW_01 与 Core_SW_02 的证据）
    > 或跨观测时间窗口的联合证据评估，属于后续跨主体时空兼容性扩展范围。

    Args:
        left: 左侧证据记录。
        right: 右侧待联合比较的证据记录。

    Returns:
        联合适用性判定结果 `EvidenceApplicability`。
    """
    if (
        left.case_id != right.case_id
        or left.subject_key != right.subject_key
        or left.version.observed_at != right.version.observed_at
        or left.parser_version != right.parser_version
    ):
        return EvidenceApplicability.NOT_APPLICABLE

    return _compare_versions(
        (left.version.config_epoch, right.version.config_epoch),
        (left.version.state_epoch, right.version.state_epoch),
        (left.semantic_model_version, right.semantic_model_version),
    )


def _compare_versions(*pairs: tuple[str | None, str | None]) -> EvidenceApplicability:
    r"""对多组 (实际版本, 目标版本) 元组进行三值对比。

    - 若任意一组双方均非空且不相等：返回 `NOT_APPLICABLE`；
    - 若任意一组存在至少一方为 `None`（未知）：返回 `UNKNOWN`；
    - 若所有组均非空且相等：返回 `APPLICABLE`。
    """
    if any(actual and target and actual != target for actual, target in pairs):
        return EvidenceApplicability.NOT_APPLICABLE
    if any(not actual or not target for actual, target in pairs):
        return EvidenceApplicability.UNKNOWN
    return EvidenceApplicability.APPLICABLE
