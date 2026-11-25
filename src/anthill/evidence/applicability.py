"""Scope and version checks for evidence reuse."""

from collections.abc import Sequence
from enum import StrEnum

from pydantic import AwareDatetime

from anthill.contracts.enums import TargetTimeSemantics
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord, VersionAnchor


class EvidenceApplicability(StrEnum):
    r"""证据时效性与版本适用性判定结果（三值逻辑）。

    - `APPLICABLE`：证据严格满足评估上下文的版本、时间与模型契约，可直接用于判定。
    - `NOT_APPLICABLE`：证据在主体、时间点、Epoch 或模型版本上与目标条件发生明确冲突，不可复用。
    - `UNKNOWN`：目标条件或证据记录中存在未声明的 Epoch 或语义版本，无法在数学上证明同步或兼容。
    """

    APPLICABLE = "APPLICABLE"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    UNKNOWN = "UNKNOWN"


class JointEvidenceKind(StrEnum):
    r"""联合证据兼容性判定的联合场景（设计 3.6 的 $\operatorname{Compatible}(e_i,e_j,p,\chi)$）。

    每一种 `kind` 定义“这两条证据要在什么意义上被放在一起解释”。关键原则：**永远不
    为了放行一个场景而放宽校验**——没有共同瞬间、作用域不一致或版本明确冲突时，
    落到 `UNKNOWN` / `NOT_APPLICABLE` 而不是猜测。

    | kind | 场景 | 联合基础 |
    | --- | --- | --- |
    | `SAME_SUBJECT_SLICE` | A-strict：同主体同瞬时切片 | 同 case / 同 subject / 同 `observed_at` |
    | `CONFIG_SNAPSHOT` | A-config：同一快照组合 | 同 `observation_id` + 同非空 `digest` |
    | `SAME_DEVICE_CONFIG_STATE` | B：同一设备的配置 + 运行状态 | 同作用域 + 共同瞬间 |
    | `CROSS_DEVICE_CONFIG` | C：跨设备结构性配置 | 同部署级 `config_epoch` + 共同瞬间 |
    | `CROSS_DEVICE_TRANSIENT` | D：跨设备瞬态（VRRP 双主） | 共同瞬间 + 稳定 `state_epoch` 基线 |
    | `CROSS_TIME_HISTORICAL` | E：跨时间历史组合 | 同一历史窗口 + 各自窗口内对齐 |
    """

    SAME_SUBJECT_SLICE = "SAME_SUBJECT_SLICE"
    CONFIG_SNAPSHOT = "CONFIG_SNAPSHOT"
    SAME_DEVICE_CONFIG_STATE = "SAME_DEVICE_CONFIG_STATE"
    CROSS_DEVICE_CONFIG = "CROSS_DEVICE_CONFIG"
    CROSS_DEVICE_TRANSIENT = "CROSS_DEVICE_TRANSIENT"
    CROSS_TIME_HISTORICAL = "CROSS_TIME_HISTORICAL"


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
    a &= (t^{\mathrm{start}}, t^{\mathrm{end}}, \nu^{\mathrm{cfg}}_e,
         \nu^{\mathrm{state}}_e, \sigma_e), \\
    \chi &= (t^{\mathrm{target}}, t^{\mathrm{target}}_{end}, \mu^{\mathrm{time}},
             \nu^{\mathrm{target}}_{\mathrm{cfg}},
             \nu^{\mathrm{target}}_{\mathrm{state}}, \mu).
    \end{aligned}
    \]

    时间维度只负责**对齐**（`_temporal_alignment`），版本维度负责**兼容**
    （`_compare_versions`）；两者按 `NOT_APPLICABLE` ≻ `UNKNOWN` ≻ `APPLICABLE`
    合并。提供什么语义、该语义是否要求贯穿整个窗口，由 `EvaluationContext`
    的 `target_time_semantics` 声明，本函数不替调用方选择。

    **时间对齐规则（P1-2）**

    - `target_time=None`（默认 `CURRENT`）：不施加精确时间约束；
    - 只给出 `target_time`（终点为 `None`）：精确瞬态，采集完成时间必须完全一致；
    - 给出 `[target_time, target_time_end]`：
      - `WITHIN_WINDOW`：`observed_at` 落在窗口内即可；
      - `HOLDS_THROUGHOUT`：需要证据查询窗口覆盖整个目标窗口（显式连续性依据），
        否则 `UNKNOWN`——单点观测不能自己变成“贯穿到底”；
      - `COEXISTENT`（单条对齐）：同窗口内观测即可，真正的共存由联合作用域裁决。

    **不变量与关键原则（INV-06）**

    1. **主体与 Case 强绑定**：跨 Case 或主体键不一致的证据绝对不可复用。
    2. **查询窗口 ≠ 事实有效区间**：`collection_started_at/ended` 只是查询执行窗口，
        只有 `HOLDS_THROUGHOUT` 且查询窗口覆盖目标窗口时才构成贯穿的连续性依据。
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
    return assess_applicability_detail(
        record, evaluation, case_id=case_id, subject_key=subject_key,
        parser_version=parser_version,
    )[0]


def assess_applicability_detail(
    record: EvidenceRecord,
    evaluation: EvaluationContext,
    *,
    case_id: str,
    subject_key: str,
    parser_version: str | None = None,
    config_only: bool = False,
) -> tuple[EvidenceApplicability, str | None]:
    """Return the existing applicability verdict and its first decisive cause."""
    no = EvidenceApplicability.NOT_APPLICABLE
    unknown = EvidenceApplicability.UNKNOWN
    if record.case_id != case_id:
        return no, "APPLICABILITY.CASE_MISMATCH"
    if record.subject_key != subject_key:
        return no, "APPLICABILITY.SUBJECT_MISMATCH"
    temporal = _temporal_alignment(record, evaluation)
    if temporal is no:
        return no, "APPLICABILITY.TEMPORAL_MISMATCH"
    if parser_version is not None and record.parser_version != parser_version:
        return no, "APPLICABILITY.PARSER_UNSUPPORTED"
    pairs = ((record.version.config_epoch, evaluation.config_epoch),)
    if not config_only:
        pairs += ((record.version.state_epoch, evaluation.state_epoch),)
    elif evaluation.config_epoch is None:
        # With no explicit target, a config snapshot still needs its own anchored version.
        pairs = ((record.version.config_epoch, record.version.config_epoch),)
    version = _compare_versions(*pairs)
    model = _compare_versions((record.semantic_model_version, evaluation.evidence_model_version))
    if version is no:
        return no, "APPLICABILITY.VERSION_CONFLICT"
    if model is no:
        return no, "APPLICABILITY.SEMANTIC_MODEL_MISMATCH"
    if version is unknown or model is unknown:
        return unknown, "APPLICABILITY.VERSION_UNKNOWN"
    if temporal is unknown or (
        config_only and evaluation.target_time_end is not None
        and evaluation.target_time_semantics is TargetTimeSemantics.HOLDS_THROUGHOUT
    ):
        return unknown, "APPLICABILITY.TEMPORAL_UNKNOWN"
    return EvidenceApplicability.APPLICABLE, None


def config_snapshot_applies(
    record: EvidenceRecord, evaluation: EvaluationContext, *, semantic_model_version: str
) -> bool:
    """Check a config-only snapshot against time and any explicit config epoch.

    Runtime state epochs do not identify configuration. A configured target epoch
    requires a matching attestation. Current evidence is selected by the ledger.
    """
    config_evaluation = evaluation.model_copy(
        update={"semantic_model_version": semantic_model_version}
    )
    verdict, _ = assess_applicability_detail(
        record, config_evaluation, case_id=record.case_id, subject_key=record.subject_key,
        config_only=True,
    )
    return verdict is EvidenceApplicability.APPLICABLE


def _temporal_alignment(
    record: EvidenceRecord, evaluation: EvaluationContext
) -> EvidenceApplicability:
    r"""时间维度对齐：只判断“这条证据能否覆盖目标时间条件”。

    返回 `APPLICABLE` 或 `NOT_APPLICABLE` / `UNKNOWN` 之一。见 `assess_applicability`
    的对齐规则。`UNKNOWN` 表示“无法证明时间对齐”（例如缺少贯穿窗口的连续性依据），
    不是“兼容”。
    """
    start = evaluation.target_time
    end = evaluation.target_time_end
    if start is None:
        # CURRENT：不施加精确时间约束
        return EvidenceApplicability.APPLICABLE
    if end is None:
        # 只有一个精确目标瞬态：采集完成时间必须完全一致
        if record.version.observed_at == start:
            return EvidenceApplicability.APPLICABLE
        return EvidenceApplicability.NOT_APPLICABLE
    if evaluation.target_time_semantics is TargetTimeSemantics.HOLDS_THROUGHOUT:
        started = record.version.collection_started_at
        ended_at = record.version.collection_ended_at
        if started is not None and ended_at is not None and started <= start and ended_at >= end:
            return EvidenceApplicability.APPLICABLE
        # 浏览了整窗的查询窗口是“贯穿”的显式连续性依据；没有它就不能证明贯穿。
        return EvidenceApplicability.UNKNOWN
    # WITHIN_WINDOW / COEXISTENT（单条对齐）/ 其余窗口语义
    if start <= record.version.observed_at <= end:
        return EvidenceApplicability.APPLICABLE
    return EvidenceApplicability.NOT_APPLICABLE


def assess_joint_applicability(
    left: EvidenceRecord,
    right: EvidenceRecord,
    *,
    evaluation: EvaluationContext | None = None,
    kind: JointEvidenceKind = JointEvidenceKind.SAME_SUBJECT_SLICE,
) -> EvidenceApplicability:
    r"""检查两份证据能否在指定的联合场景下被放在一起解释。

    设计文档 3.3 / 3.6 定义：

    \[
    \operatorname{Compatible}(e_i, e_j, p, \chi)
    \in \{\mathrm{YES}, \mathrm{NO}, \mathrm{UNKNOWN}\}
    \]

    本函数是 $\operatorname{Compatible}$ 的实现载体，按 `kind` 分派到各场景的规则。
    默认 `kind=SAME_SUBJECT_SLICE` 保持历史用途（Checkers 的冲突消解），但把
    “不同 `observed_at` 的同一主体观测”从 `NOT_APPLICABLE` 修正为 `UNKNOWN`：
    两次不同瞬间的观测不是同一个时片的证据，不能证明它们互相矛盾，也不能挑一条
    当“更新的真相”。

    **三值合并语义**

    - 主体、Case、parser 或同一维度上的版本**明确冲突** → `NOT_APPLICABLE`；
    - 缺共同瞬间、缺作用域、某一版本 `None` → `UNKNOWN`（无法证明，宁可不判）；
    - 所有维度明确一致 → `APPLICABLE`。

    Args:
        left: 左侧证据记录。
        right: 右侧待联合比较的证据记录。
        evaluation: 可选评估上下文；`CROSS_TIME_HISTORICAL` 必需（作为历史窗口），
            其它场景可省略。
        kind: 联合场景；默认 `SAME_SUBJECT_SLICE`。

    Returns:
        联合适用性判定结果 `EvidenceApplicability`。
    """
    if kind is JointEvidenceKind.SAME_SUBJECT_SLICE:
        return _joint_same_subject_slice(left, right)
    if kind is JointEvidenceKind.CONFIG_SNAPSHOT:
        return _joint_config_snapshot(left, right)
    if kind is JointEvidenceKind.SAME_DEVICE_CONFIG_STATE:
        return _joint_same_device_config_state(left, right)
    if kind is JointEvidenceKind.CROSS_DEVICE_CONFIG:
        return _joint_cross_device_config(left, right)
    if kind is JointEvidenceKind.CROSS_DEVICE_TRANSIENT:
        return _joint_cross_device_transient(left, right)
    if kind is JointEvidenceKind.CROSS_TIME_HISTORICAL:
        return _joint_cross_time_historical(left, right, evaluation)
    return EvidenceApplicability.UNKNOWN


def assess_bundle_compatibility(
    records: Sequence[EvidenceRecord],
    *,
    evaluation: EvaluationContext | None = None,
    kind: JointEvidenceKind = JointEvidenceKind.SAME_SUBJECT_SLICE,
) -> EvidenceApplicability:
    r"""对**整组**证据做联合兼容性检查，而不是两两配对后假设整体一致。

    **为什么不能只做两两检查**

    两两兼容不可传递：`Compatible(a,b)=YES` 且 `Compatible(b,c)=YES` 不保证
    `Compatible(a,c)=YES`（例如 `a`、`c` 观测时刻不同，各自都与 `b` 在某个瞬态
    交集）。集合级检查因此要求一个**覆盖整组的全局基础**：

    - 瞬态类场景（`SAME_SUBJECT_SLICE` / `SAME_DEVICE_CONFIG_STATE` /
      `CROSS_DEVICE_TRANSIENT` / `CROSS_DEVICE_CONFIG`）：要么全部 `observed_at`
      相等，要么所有查询窗口的**交集非空**；
    - 历史类场景（`CROSS_TIME_HISTORICAL`）：所有 `observed_at` 都必须落在
      `evaluation` 的历史窗口内。

    在此基础之上再检查各必须在组内一致的版本维度。

    Args:
        records: 待检查的证据记录序列（至少两条才有联合意义）。
        evaluation: 可选评估上下文；`CROSS_TIME_HISTORICAL` 必需。
        kind: 联合场景。

    Returns:
        整组联合兼容性 `EvidenceApplicability`。空集合返回 `UNKNOWN`；
        单条返回 `APPLICABLE`（一组只有自己天然自洽）。
    """
    if not records:
        return EvidenceApplicability.UNKNOWN
    if len(records) == 1:
        return EvidenceApplicability.APPLICABLE
    case = records[0].case_id
    if any(record.case_id != case for record in records):
        return EvidenceApplicability.NOT_APPLICABLE

    if kind is JointEvidenceKind.SAME_SUBJECT_SLICE:
        if any(record.subject_key != records[0].subject_key for record in records):
            return EvidenceApplicability.NOT_APPLICABLE
        if len({record.version.observed_at for record in records}) > 1:
            return EvidenceApplicability.UNKNOWN
        scope = _scope_bundle_consistent(records)
        if scope is not None:
            return scope
        return _dimension_consistent(
            records,
            ("version.config_epoch", "version.state_epoch", "semantic_model_version"),
        )

    if kind is JointEvidenceKind.CONFIG_SNAPSHOT:
        first = records[0]
        same_snapshot = all(
            record.observation_id == first.observation_id
            and record.source_config_digest == first.source_config_digest
            for record in records
        )
        if first.source_config_digest is None:
            return EvidenceApplicability.UNKNOWN
        if not same_snapshot:
            return EvidenceApplicability.NOT_APPLICABLE
        return _dimension_consistent(
            records, ("version.config_epoch", "version.state_epoch", "semantic_model_version")
        )

    if kind in (
        JointEvidenceKind.SAME_DEVICE_CONFIG_STATE,
        JointEvidenceKind.CROSS_DEVICE_CONFIG,
        JointEvidenceKind.CROSS_DEVICE_TRANSIENT,
    ):
        if _bundle_common_interval(records) is None:
            return EvidenceApplicability.UNKNOWN
        if kind is JointEvidenceKind.CROSS_DEVICE_TRANSIENT:
            # 瞬态联合要求所有记录共享同一稳定状态基线。
            return _dimension_consistent(records, ("version.state_epoch",))
        if kind is JointEvidenceKind.CROSS_DEVICE_CONFIG:
            return _dimension_consistent(
                records, ("version.config_epoch", "semantic_model_version")
            )
        # SAME_DEVICE_CONFIG_STATE：同作用域 + 共同瞬间。
        scope = _scope_bundle_consistent(records)
        if scope is not None:
            return scope
        return _dimension_consistent(
            records, ("version.config_epoch", "version.state_epoch", "semantic_model_version")
        )

    if kind is JointEvidenceKind.CROSS_TIME_HISTORICAL:
        if evaluation is None or evaluation.target_time is None:
            return EvidenceApplicability.UNKNOWN
        end = evaluation.target_time_end or evaluation.target_time
        for record in records:
            if not (
                evaluation.target_time <= record.version.observed_at <= end
            ):
                return EvidenceApplicability.NOT_APPLICABLE
        worst: EvidenceApplicability | None = None
        for record in records:
            aligned = _historical_alignment(record, evaluation)
            worst = aligned if worst is None else _merge(worst, aligned)
        return worst or EvidenceApplicability.UNKNOWN

    return EvidenceApplicability.UNKNOWN


def config_facts_can_be_combined(
    left: EvidenceRecord, right: EvidenceRecord
) -> bool:
    r"""第一版**保守**的配置事实组合判据（Step 2 / 2-0 冻结）。

    **为什么必须独立存在**

    `assess_joint_applicability` 要求 `left.subject_key == right.subject_key`，且
    `_compare_versions` 只比较 `config_epoch` / `state_epoch` /
    `semantic_model_version`。但配置组合恰恰要把 **Peer 配置 / Peer Group /
    Route-map 定义 / Prefix-list** 这些**不同主体**的事实放在一起；而且
    `config_epoch = clab:<lab>:<engine>` 是**部署级标识**，同一部署内改配置
    （例如加入 `FROM-ISP deny 5`）它不会变。仅靠现有判据，10:00 的绑定与 10:05
    的策略定义会被错误地联合解释。

    **保存 Digest 不等于检查 Digest**：`EvidenceRecord.source_config_digest` 已经
    落库，本函数才让它在裁决前真正生效。

    **判据**

    \[
    \operatorname{Combinable}(e_1,e_2) \iff
    \mathrm{cid}_1=\mathrm{cid}_2
    \ \land\ \mathrm{oid}_1=\mathrm{oid}_2
    \ \land\ \delta_1=\delta_2\neq\bot
    \]

    优先要求两条事实来自**同一份 Configuration Snapshot**：同 Case、同 Observation、
    同配置内容摘要。这是第一版最保守、最简单的规则。

    **六条语义边界**

    1. **不是通用适用性函数**：它只管「配置材料之间能否组合」，不返回
       `EvidenceApplicability` 三值，也不替代 `assess_applicability`。
       - 判断**一条独立的直接绑定**是否存在：可以单独使用它的完整正向见证，
         **不调用**本函数；
       - 把多个配置事实**组合**成有效配置语义时：必须先过本函数。
    2. **不要求同 `subject_key`**（与 `SAME_SUBJECT_SLICE` 的关键区别）：
       组合对象天然是不同主体的事实。
    3. **`view` 已由 `observation_id` 覆盖**：2-a 规定一次读取只发一条命令、不同
       视图不合并成一份 Snapshot，因此同 Observation 隐含同视图。跨 Snapshot
       组合时 `view` 必须显式参与完整性审查，那是后续扩展，本函数不放宽。
    4. **Digest 不等 ≠ `INCONSISTENT`**：$\delta$ 是**来源快照身份**，不是任意两份
       配置的全局等价判据。不同视图的全文 Digest 不等，不表示其中相同的配置事实
       必然冲突。本函数返回 `False` 的含义只有「**不可组合**」，绝不签发冲突结论。
       将来跨 Snapshot 组合需按配置版本、读取时间窗口、视图完整性与设备配置
       变更记录建立兼容规则。
    5. **`None` 不是通配**：任一 $\delta=\bot$ → 不可组合，不猜「大概是同一份」。
    6. **不代替 State Epoch**：配置与运行状态之间的因果关系仍由
       `assess_applicability` 的时间 / Epoch / $\mu$ 判据单独检查；本函数只管
       配置材料之间。

    Args:
        left: 第一条配置事实证据。
        right: 第二条待组合的配置事实证据。

    Returns:
        `True` 仅当两条事实可安全地在同一配置状态下联合解释。
    """
    return (
        left.case_id == right.case_id
        and left.observation_id == right.observation_id
        and left.source_config_digest is not None
        and left.source_config_digest == right.source_config_digest
    )


# ---------------------------------------------------------------------------
# 联合场景实现
# ---------------------------------------------------------------------------


def _joint_same_subject_slice(
    left: EvidenceRecord, right: EvidenceRecord
) -> EvidenceApplicability:
    r"""场景 A-strict：同主体、同瞬时切片。"""
    if (
        left.case_id != right.case_id
        or left.subject_key != right.subject_key
        or left.parser_version != right.parser_version
    ):
        return EvidenceApplicability.NOT_APPLICABLE
    scope = _scope_gate(left.version.version_scope, right.version.version_scope)
    if scope is not None:
        return scope
    if left.version.observed_at != right.version.observed_at:
        # 两次不同瞬间的观测不是同一个时片；没有共同瞬间 → 无法联合（保持未知）。
        return EvidenceApplicability.UNKNOWN
    return _compare_versions(
        (left.version.config_epoch, right.version.config_epoch),
        (left.version.state_epoch, right.version.state_epoch),
        (left.semantic_model_version, right.semantic_model_version),
    )


def _joint_config_snapshot(
    left: EvidenceRecord, right: EvidenceRecord
) -> EvidenceApplicability:
    r"""场景 A-config：同一份配置快照的组合（不同主体允许）。"""
    if left.case_id != right.case_id:
        return EvidenceApplicability.NOT_APPLICABLE
    if left.observation_id != right.observation_id:
        return EvidenceApplicability.NOT_APPLICABLE
    if left.source_config_digest is None or right.source_config_digest is None:
        return EvidenceApplicability.UNKNOWN
    if left.source_config_digest != right.source_config_digest:
        return EvidenceApplicability.NOT_APPLICABLE
    scope = _scope_gate(left.version.version_scope, right.version.version_scope)
    if scope is not None:
        return scope
    return _compare_versions(
        (left.version.config_epoch, right.version.config_epoch),
        (left.version.state_epoch, right.version.state_epoch),
        (left.semantic_model_version, right.semantic_model_version),
    )


def _joint_same_device_config_state(
    left: EvidenceRecord, right: EvidenceRecord
) -> EvidenceApplicability:
    r"""场景 B：同一设备的配置事实 + 运行状态事实。"""
    if left.case_id != right.case_id or left.parser_version != right.parser_version:
        return EvidenceApplicability.NOT_APPLICABLE
    scope = _scope_gate(left.version.version_scope, right.version.version_scope)
    if scope is not None:
        return scope
    if _common_instant(left.version, right.version) is None:
        return EvidenceApplicability.UNKNOWN
    return _compare_versions(
        (left.version.config_epoch, right.version.config_epoch),
        (left.version.state_epoch, right.version.state_epoch),
        (left.semantic_model_version, right.semantic_model_version),
    )


def _joint_cross_device_config(
    left: EvidenceRecord, right: EvidenceRecord
) -> EvidenceApplicability:
    r"""场景 C：跨设备结构性配置。

    跨设备配置天然作用域不同；组合依据是**同一部署级 `config_epoch`**（
    `clab:<lab>:<engine>` 由 LabSnapshot 为整个实验打同一标签）+ 共同瞬间。
    """
    if left.case_id != right.case_id or left.parser_version != right.parser_version:
        return EvidenceApplicability.NOT_APPLICABLE
    cfg_left, cfg_right = left.version.config_epoch, right.version.config_epoch
    if cfg_left and cfg_right and cfg_left != cfg_right:
        return EvidenceApplicability.NOT_APPLICABLE
    if not (cfg_left and cfg_right):
        return EvidenceApplicability.UNKNOWN
    if _common_instant(left.version, right.version) is None:
        return EvidenceApplicability.UNKNOWN
    return _compare_versions(
        (left.semantic_model_version, right.semantic_model_version),
    )


def _joint_cross_device_transient(
    left: EvidenceRecord, right: EvidenceRecord
) -> EvidenceApplicability:
    r"""场景 D：跨设备瞬态（如 VRRP 双主联合仲裁）。

    **双主只有在“同一瞬态 + 稳定状态基线”下才能被证明**：

    - 必须存在共同瞬间（相同 `observed_at`，或查询窗口有交集）；
    - 两者的 `state_epoch` 必须一致（同一稳定基线）；缺失 → `UNKNOWN`，不同 →
      `NOT_APPLICABLE`；
    - 正常故障切换是不同时刻/不同 `state_epoch` 下的角色变化，**不会**被判为
      “可联合的双主”——那正是要防的误报。
    """
    if left.case_id != right.case_id or left.parser_version != right.parser_version:
        return EvidenceApplicability.NOT_APPLICABLE
    left_scope, right_scope = left.version.version_scope, right.version.version_scope
    if left_scope is not None and right_scope is not None and left_scope == right_scope:
        # 同一作用域不算跨设备瞬态。
        return EvidenceApplicability.NOT_APPLICABLE
    if _common_instant(left.version, right.version) is None:
        return EvidenceApplicability.UNKNOWN
    state_left, state_right = left.version.state_epoch, right.version.state_epoch
    if state_left and state_right and state_left != state_right:
        return EvidenceApplicability.NOT_APPLICABLE
    if not (state_left and state_right):
        return EvidenceApplicability.UNKNOWN
    return _compare_versions(
        (left.version.config_epoch, right.version.config_epoch),
        (left.semantic_model_version, right.semantic_model_version),
    )


def _joint_cross_time_historical(
    left: EvidenceRecord,
    right: EvidenceRecord,
    evaluation: EvaluationContext | None,
) -> EvidenceApplicability:
    r"""场景 E：跨时间历史组合。

    只有在 `evaluation` 给出明确的历史目标窗口时，两条时间不同的证据才能被放进
    同一个历史上下文解释；两条都必须在该窗口内对齐到该上下文（`_historical_alignment`）。
    """
    if left.case_id != right.case_id or left.parser_version != right.parser_version:
        return EvidenceApplicability.NOT_APPLICABLE
    if evaluation is None or evaluation.target_time is None:
        return EvidenceApplicability.UNKNOWN
    left_aligned = _historical_alignment(left, evaluation)
    if left_aligned is EvidenceApplicability.NOT_APPLICABLE:
        return EvidenceApplicability.NOT_APPLICABLE
    right_aligned = _historical_alignment(right, evaluation)
    if right_aligned is EvidenceApplicability.NOT_APPLICABLE:
        return EvidenceApplicability.NOT_APPLICABLE
    return _merge(left_aligned, right_aligned)


def _historical_alignment(
    record: EvidenceRecord, evaluation: EvaluationContext
) -> EvidenceApplicability:
    r"""把一条记录对齐到历史上下文：窗口内观测 + 与上下文声明的版本无冲突。"""
    if evaluation.target_time is None:
        return EvidenceApplicability.APPLICABLE
    end = evaluation.target_time_end or evaluation.target_time
    if not (evaluation.target_time <= record.version.observed_at <= end):
        return EvidenceApplicability.NOT_APPLICABLE
    return _compare_versions(
        (record.version.config_epoch, evaluation.config_epoch),
        (record.version.state_epoch, evaluation.state_epoch),
        (record.semantic_model_version, evaluation.evidence_model_version),
    )


# ---------------------------------------------------------------------------
# 共享辅助
# ---------------------------------------------------------------------------


def _compare_versions(
    *pairs: tuple[str | None, str | None],
    scope: tuple[str | None, str | None] | None = None,
) -> EvidenceApplicability:
    r"""对多组 (实际版本, 目标版本) 元组进行三值对比。

    - 若任意一组双方均非空且不相等：返回 `NOT_APPLICABLE`；
    - 若给出 `scope` 且双方作用域不同（含一侧缺失）：返回 `UNKNOWN`
      （不同命名空间上的相同标签不可比较，也不构成冲突）；
    - 若任意一组存在至少一方为 `None`（未知）：返回 `UNKNOWN`；
    - 若所有组均非空且相等：返回 `APPLICABLE`。
    """
    if any(actual and target and actual != target for actual, target in pairs):
        return EvidenceApplicability.NOT_APPLICABLE
    if scope is not None:
        left_scope, right_scope = scope
        if left_scope is not None and right_scope is not None and left_scope != right_scope:
            return EvidenceApplicability.UNKNOWN
        if (left_scope is None) != (right_scope is None):
            return EvidenceApplicability.UNKNOWN
    if any(not actual or not target for actual, target in pairs):
        return EvidenceApplicability.UNKNOWN
    return EvidenceApplicability.APPLICABLE


def _scope_gate(
    left_scope: str | None, right_scope: str | None
) -> EvidenceApplicability | None:
    r"""作用域门：同作用域才能继续；未知作用域返回 `UNKNOWN`；全部未声明则放行。"""
    if left_scope is None or right_scope is None:
        if left_scope is None and right_scope is None:
            return None
        return EvidenceApplicability.UNKNOWN
    if left_scope != right_scope:
        return EvidenceApplicability.UNKNOWN
    return None


def _scope_bundle_consistent(records: Sequence[EvidenceRecord]) -> EvidenceApplicability | None:
    r"""整组作用域一致性：全部同一作用域（或全部未声明）才放行。"""
    scopes = {record.version.version_scope for record in records}
    if len(scopes) == 1:
        return None
    return EvidenceApplicability.UNKNOWN


def _common_instant(
    first: VersionAnchor, second: VersionAnchor
) -> object | None:
    r"""两条锚点之间可证明存在的共同瞬间。

    相同 `observed_at` 优先；否则要求两者都有查询窗口且窗口交集非空。
    返回共同瞬间（交集起点）或 `None`（无法证明同时刻）。
    """
    if first.observed_at == second.observed_at:
        return first.observed_at
    if (
        first.collection_started_at is not None
        and first.collection_ended_at is not None
        and second.collection_started_at is not None
        and second.collection_ended_at is not None
    ):
        start = max(first.collection_started_at, second.collection_started_at)
        end = min(first.collection_ended_at, second.collection_ended_at)
        if start <= end:
            return start
    return None


def _bundle_common_interval(records: Sequence[EvidenceRecord]) -> object | None:
    r"""整组记录的全局共同瞬间基础。

    **不是两两检查**：所有 `observed_at` 相等才算精确共同瞬间；否则要求全部记录
    都有查询窗口且**所有窗口的交集非空**。这保证“整组在同一瞬态可联合”，
    避免 `(a,b)` / `(b,c)` 相容而 `(a,c)` 不相容时的整体误判。
    """
    if not records:
        return None
    times = {record.version.observed_at for record in records}
    if len(times) == 1:
        return records[0].version.observed_at
    starts = [record.version.collection_started_at for record in records]
    ends = [record.version.collection_ended_at for record in records]
    definite_starts: list[AwareDatetime] = []
    definite_ends: list[AwareDatetime] = []
    for start, end in zip(starts, ends, strict=True):
        if start is None or end is None:
            return None
        definite_starts.append(start)
        definite_ends.append(end)
    start = max(definite_starts)
    end = min(definite_ends)
    if start <= end:
        return start
    return None


_VERSION_ATTRIBUTES = frozenset(
    {"version.config_epoch", "version.state_epoch", "version.version_scope"}
)


def _dimension_consistent(
    records: Sequence[EvidenceRecord], dimensions: tuple[str, ...]
) -> EvidenceApplicability:
    r"""整组在指定版本维度上的一致性（三值）。

    - 任一维度出现两个以上不同的非空值 → `NOT_APPLICABLE`（明确冲突）；
    - 任一维度有 `None`（未知）参与且非全部一致 → `UNKNOWN`；
    - 全部维度的非空值都一致 → `APPLICABLE`。
    """
    worst: EvidenceApplicability = EvidenceApplicability.APPLICABLE
    for dimension in dimensions:
        values = {
            _version_dimension(record, dimension) for record in records
        }
        non_none = {value for value in values if value is not None}
        if len(non_none) > 1:
            return EvidenceApplicability.NOT_APPLICABLE
        if not non_none or len(values) > 1:
            worst = _merge(worst, EvidenceApplicability.UNKNOWN)
    return worst


def _version_dimension(record: EvidenceRecord, dimension: str) -> object | None:
    """按 `version.<field>` / 顶层字段名取值，供集合一致性检查使用。"""
    if dimension in _VERSION_ATTRIBUTES:
        field = dimension.split(".", 1)[1]
        return getattr(record.version, field)
    return getattr(record, dimension)


def _merge(*results: EvidenceApplicability) -> EvidenceApplicability:
    r"""按 `NOT_APPLICABLE` ≻ `UNKNOWN` ≻ `APPLICABLE` 合并多个三值结论。"""
    if any(result is EvidenceApplicability.NOT_APPLICABLE for result in results):
        return EvidenceApplicability.NOT_APPLICABLE
    if any(result is EvidenceApplicability.UNKNOWN for result in results):
        return EvidenceApplicability.UNKNOWN
    return EvidenceApplicability.APPLICABLE
