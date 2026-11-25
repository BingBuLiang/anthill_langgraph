from pydantic import AwareDatetime, Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    TargetTimeSemantics,
)


class VersionAnchor(StrictModel):
    r"""证据片段所绑定的观测时间窗口与版本锚点。

    **形式化定义**

    设：

    - $\mathcal T$ 为时间轴，$\mathcal T_{\mathrm{aware}}\subseteq\mathcal T$
      为带明确时区的时间点集合；
    - $\mathcal V_{cfg}$ 为配置版本标签空间；
    - $\mathcal V_{state}$ 为运行状态版本标签空间；
    - $\sigma^{version}$ 为版本作用域字符串空间；
    - $\bot$ 表示“版本未知或未声明”。

    设计文档中的完整版本锚点为

    \[
    \mathrm{VersionAnchor}_j
    =(\tau_j^{start},\tau_j^{end},
    \nu_j^{cfg},\nu_j^{state},\sigma_j^{version}),
    \]

    本类完整承载该五元组：

    - $\tau^{start},\tau^{end}$ 是**采集查询**的起止时间窗口
      （`collection_started_at` / `collection_ended_at`）；
    - $t=\tau^{end}$ 是物理采集完成时间点（`observed_at`）；
    - $\nu^{cfg},\nu^{state}$ 是配置 / 状态版本标签；
    - $\sigma^{version}$ 是版本作用域（`version_scope`）。

    **符号约定**

    | 符号 | 含义 | 对应字段 |
    | --- | --- | --- |
    | $t$ | 采集完成时间点，必须带时区 | `observed_at` |
    | $\tau^{start}$ | 查询起始时间（可选） | `collection_started_at` |
    | $\tau^{end}$ | 查询结束时间（可选） | `collection_ended_at` |
    | $\nu^{cfg}$ | 配置版本标签；$\bot$ 表示未知 | `config_epoch` |
    | $\nu^{state}$ | 运行状态版本标签；$\bot$ 表示未知 | `state_epoch` |
    | $\sigma^{version}$ | 版本作用域/资源范围 | `version_scope` |
    | $\bot$ | 未声明或未知，对应 `None` | `None` |

    **不变量与语义**

    1. **时间必须可比较**：$t\in\mathcal T_{\mathrm{aware}}$。
        本类使用 `AwareDatetime`，拒绝无时区的本地时间。

    2. **查询窗口不是事实有效区间（INV 关键区别）**：

        \[
        [\tau^{start},\tau^{end}]
        \neq
        \text{“该事实曾经成立的有效区间”}.
        \]

        `collection_started_at` / `collection_ended_at` 描述的是**查询执行**占用
        了哪个物理窗口，不是“这份配置/状态在该区间内持续有效”。下游绝不能用
        查询窗口冒充状态持久区间；只有显式的持续语义（如 `HOLDS_THROUGHOUT`
        的连续性依据）才有资格讨论“贯穿整个窗口”。

    3. **未知不等于通配**：

        \[
        \nu=\bot
        \;\not\Rightarrow\;
        \forall \nu':\ \operatorname{Compatible}(\nu,\nu').
        \]

        `None` 只表示“没有声明这个版本”，不能解释为“与任意版本兼容”，
        也不能解释为“最新版本”。

    4. **Epoch 是作用域局部的**：相同字符串标签不证明两次观测发生在同一瞬间；
        **不同作用域（`version_scope` 不同）上的相同 Epoch 标签不可直接比较**。
        Epoch 不是全局单调时钟，也不是全网同步快照。

    5. **配置版本与状态版本分离**：$\nu^{cfg}$ 与 $\nu^{state}$ 描述不同维度。
        配置未变化不意味着运行状态未变化；反之亦然。

    6. **锚点不是有效性结论**：版本锚点只回答“这条证据来自何时、哪个版本”，
        不回答它是否仍然 `VALID`，也不回答它是否足以裁决某个 Claim。

    **特别不能混同的事**

    - `observed_at` 是采集完成时间点；`collection_started_at`/`collection_ended_at`
      是查询执行窗口，两者都不是 Evidence 的有效区间。
    - `config_epoch` 不是 `state_epoch`，两者不能互相替代。
    - Epoch 标签不是物理时间戳，也不是全局版本号。
    - 版本锚点相同不代表证据内容相同；内容身份由 `EvidenceRef.evidence_id` 等维护。
    - 相同 Epoch 字符串出现在不同 `version_scope` 上不构成“同版本”。

    **当前实现边界**

    本类校验：

    - `observed_at` 是带时区的 `AwareDatetime`；
    - 两个 Epoch 字段为 `str | None`；
    - 若同时给出查询起止时间，则 $t^{start}\le t^{end}$；
    - `version_scope` 为 `str | None`。

    以下约束不在模型内：

    - Epoch 的语法、唯一性与存在性；
    - Epoch 之间的先后关系或兼容性；
    - 跨 Evidence 的时空兼容性检查；
    - 版本变化后的自动失效。

    Attributes:
        config_epoch: 配置版本标签 $\nu^{cfg}$；`None` 表示未知，不是通配符。
        state_epoch: 运行状态版本标签 $\nu^{state}$；`None` 表示未知，不是通配符。
        observed_at: 物理采集完成时间点 $t$，必须带时区。
        collection_started_at: 查询起始时间 $\tau^{start}$；`None` 表示未记录。
        collection_ended_at: 查询结束时间 $\tau^{end}$；`None` 表示未记录。
        version_scope: 版本作用域 $\sigma^{version}$（设备 / 资源 / 来源命名空间）；
            `None` 表示未声明，同 Epoch 标签跨作用域不可比较。
    """

    config_epoch: str | None = None
    state_epoch: str | None = None
    observed_at: AwareDatetime
    collection_started_at: AwareDatetime | None = None
    collection_ended_at: AwareDatetime | None = None
    version_scope: str | None = None

    @model_validator(mode="after")
    def _collection_window_is_ordered(self) -> "VersionAnchor":
        """查询窗口（若给出）必须非空且起始不晚于结束。"""
        if (
            self.collection_started_at is not None
            and self.collection_ended_at is not None
            and self.collection_started_at > self.collection_ended_at
        ):
            raise ValueError("collection window must start at or before it ends")
        return self


class EvaluationContext(StrictModel):
    r"""一次 Claim 验证所固定的目标时间、目标版本与语义版本条件。

    **形式化定义**

    设 $\Sigma$ 为字符串空间。设计文档把单次检查上下文定义为

    \[
    \chi=(\tau^{target},\nu^{target},\mu),
    \]

    其中：

    - $\tau^{target}$ 是目标时间点或时间窗口；
    - $\nu^{target}$ 是目标配置/状态版本约束；
    - $\mu$ 是 Checker、模型与语义版本要求。

    本类把 $\nu^{target}$ 拆成配置与状态两个维度，因此实现中的上下文是

    \[
    \chi^{(\mathrm{impl})}
    =(t^{target},\nu^{target}_{cfg},
    \nu^{target}_{state},\mu),
    \]

    其中 $t^{target}$、$\nu^{target}_{cfg}$、$\nu^{target}_{state}$
    均允许为 $\bot$，而 $\mu$ 必须是非空字符串。

    该上下文回答的是：“要在什么时间、什么版本状态下，
    用哪套 Checker/模型语义来解释这个 Claim？”

    **符号约定**

    | 符号 | 含义 | 对应字段 |
    | --- | --- | --- |
    | $t^{target}$ | 目标时间起点；$\bot$ 表示未指定 | `target_time` |
    | $t^{target}_{end}$ | 目标时间窗口终点；$\bot$ 表示单瞬态/当前 | `target_time_end` |
    | $\mu^{time}$ | 目标时间语义 | `target_time_semantics` |
    | $\nu^{target}_{cfg}$ | 目标配置版本约束；$\bot$ 表示未指定 | `config_epoch` |
    | $\nu^{target}_{state}$ | 目标状态版本约束；$\bot$ 表示未指定 | `state_epoch` |
    | $\mu$ | Checker/模型/语义版本要求，必须非空 | `checker_model_version` |
    | $\chi$ | 单次验证上下文 | 本对象整体 |
    | $\tau^{target}$ | 设计文档中的目标时间 | 对应 `target_time` + `target_time_end` |

    **不变量与语义**

    1. **语义版本要求非空**：$\mu\in\Sigma^{+}$。

    2. **未指定不等于任意值**：

        \[
        t^{target}=\bot
        \;\not\Rightarrow\;
        \text{“可以匹配任意目标时间”}.
        \]

        `None` 只表示当前未声明该约束。`target_time=None` 的默认含义是
        `CURRENT`（按当前快照验证）；显式给出目标时间后，语义由
        `target_time_semantics` 决定。

    3. **目标时间语义（$\mu^{time}$）是验证方声明，不是证据字段**：
        `TargetTimeSemantics` 由调用方按 Claim 语义选择，`assess_applicability`
        据此判定时间对齐；在某段时间内是否**持续成立**（充分性）属于
        Checker/需求，不在这里下结论。窗口语义不能凭空把单点观测扩展成
        “贯穿全程”。

    4. **上下文参与 Finding 语义，但不参与 Claim 身份**：
        同一个 Atomic Claim 可以在不同 $\chi$ 下被反复检查，
        产生不同的 Finding。$\chi$ 不应写入 Claim 的稳定身份。

    5. **目标版本不是观测版本**：$\nu^{target}$ 是“希望论断成立的时间/版本”，
        而 `VersionAnchor` 中的版本是“证据实际观测到的时间/版本”。
        两者必须通过适用性检查关联，不能因为字段同名就直接相等。

    6. **Checker 版本要求与实际执行版本分离**：
        `checker_model_version` 是本次验证要求的语义版本；
        `VerificationFinding.checker_version` 是实际执行并产生结果的版本。
        两者必须兼容，但当前模型不自动校验。

    **特别不能混同的事**

    - `EvaluationContext` 不是 `VersionAnchor`：前者是验证目标条件，
      后者是证据的观测锚点。
    - `target_time` 不是 `VersionAnchor.observed_at`：目标时间可以指向故障发生时，
      而证据可能是在之后采集的。
    - `target_time_end` 不是证据的 `collection_ended_at`：前者是验证目标窗口，
      后者是证据查询执行窗口。
    - `checker_model_version` 不是实际 `checker_version`。
    - `None` 不是“任意时间/任意版本”，也不是“最新”。
    - 只有 `target_time`（无终点）表示精确瞬态；只有在 `target_time_end` 参与时
      才是窗口语义，且仍需 `target_time_semantics` 支持才可以判“贯穿”。

    **当前实现边界**

    本类校验：

    - `target_time` 为 `AwareDatetime | None`；
    - `target_time_end` 为 `AwareDatetime | None`；
    - 两个 Epoch 字段为 `str | None`；
    - `checker_model_version` 非空；
    - 同时给出目标窗口时 $t^{target}\le t^{target}_{end}$。

    以下约束不在模型内：

    - 版本字符串的语法、排序与兼容性；
    - `None` 的具体运行时语义（由适用性/需求路由决定）；
    - 与 Evidence 版本锚点的匹配；
    - 与实际 Checker 版本的兼容性检查；
    - 目标对象或 Claim 的绑定关系。

    Attributes:
        target_time: 目标时间起点 $t^{target}$；
            `None` 表示未指定，不是任意时间。
        target_time_end: 目标时间窗口终点 $t^{target}_{end}$；
            `None` 表示单瞬态（或当前快照）。给出时表示窗口语义，
            由 `target_time_semantics` 决定如何比对。
        target_time_semantics: 目标时间语义 $\mu^{time}$，默认 `CURRENT`。
        config_epoch: 目标配置版本约束 $\nu^{target}_{cfg}$；
            `None` 表示未指定，不是通配符。
        state_epoch: 目标运行状态版本约束 $\nu^{target}_{state}$；
            `None` 表示未指定，不是通配符。
        checker_model_version: Checker 语义模型版本。
        semantic_model_version: 本次验证接受的网络事实或证据模型版本。
        semantics_profile_id: 预检选定的语义档身份。
        semantics_profile_digest: 预检选定的语义档内容摘要。
    """

    target_time: AwareDatetime | None = None
    target_time_end: AwareDatetime | None = None
    target_time_semantics: TargetTimeSemantics = TargetTimeSemantics.CURRENT
    config_epoch: str | None = None
    state_epoch: str | None = None
    checker_model_version: str = Field(min_length=1)
    semantic_model_version: str | None = Field(default=None, min_length=1)
    semantics_profile_id: str | None = Field(default=None, min_length=1)
    semantics_profile_digest: str | None = Field(
        default=None, pattern=r"^sha256:[a-f0-9]{64}$"
    )

    @property
    def evidence_model_version(self) -> str:
        """Read legacy contexts whose evidence and checker model versions shared a field."""
        return self.semantic_model_version or self.checker_model_version

    @model_validator(mode="after")
    def _target_window_is_ordered(self) -> "EvaluationContext":
        """同时给出目标窗口起止时，起点不能晚于终点。"""
        if (
            self.target_time is not None
            and self.target_time_end is not None
            and self.target_time > self.target_time_end
        ):
            raise ValueError("target window must start at or before it ends")
        return self



class Coverage(StrictModel):
    r"""证据片段所声明的观测作用域、完整性与负向证明条件。

    **形式化定义**

    设：

    - $\Sigma$ 为字符串空间；
    - $\mathcal D\subseteq\Sigma^{+}$ 为作用域描述字符串空间；
    - $\mathcal C=\{\mathrm{COMPLETE},\mathrm{PARTIAL},\mathrm{UNKNOWN}\}$
      为覆盖完整度空间；
    - $\mathcal N=\{\mathrm{CLOSED\_WORLD},\mathrm{OPEN\_WORLD},
      \mathrm{UNKNOWN}\}$ 为负向证明语义空间。

    一个 Coverage 是三元组

    \[
    \kappa_{cov}=(D,c,n)
    \in
    \mathcal D
    \times\mathcal C
    \times\mathcal N,
    \]

    其中：

    - $D$ 是作用域描述，例如
      `CE/default/ipv4/loc_rib/exact-prefix`；
    - $c$ 是该作用域实际被覆盖的程度；
    - $n$ 是该作用域是否允许把“未观察到”解释为“不存在”。

    设计文档把完整 Coverage 表达为

    \[
    \mathrm{Coverage}
    =\mathrm{Scope}+\mathrm{Completeness}+\mathrm{Semantics},
    \]

    本类对应其中的作用域、完整性和负向语义三个维度；
    更细的缺失/截断信息与来源信息不在本对象内。

    **符号约定**

    | 符号 | 含义 | 对应字段 |
    | --- | --- | --- |
    | $D$ | 观测作用域与语义描述 | `domain` |
    | $c$ | 覆盖完整度 | `completeness` |
    | $n$ | 负向证明语义 | `negative_proof` |
    | $\kappa_{cov}$ | 证据的 Coverage 分量 | 本对象整体 |

    其中 $c$ 与 $n$ 的取值分别为：

    | 字段 | 值 | 含义 |
    | --- | --- | --- |
    | $c$ | `COMPLETE` | 指定作用域已被完整覆盖 |
    | $c$ | `PARTIAL` | 只覆盖了部分对象或部分数据 |
    | $c$ | `UNKNOWN` | 覆盖完整度未知 |
    | $n$ | `CLOSED_WORLD` | 闭域语义生效，未观察到可作为不存在依据 |
    | $n$ | `OPEN_WORLD` | 开域语义，未观察到不能推出不存在 |
    | $n$ | `UNKNOWN` | 负向证明语义未知 |

    **不变量与语义**

    1. **作用域非空**：$D\in\Sigma^{+}$。

    2. **两个维度相互独立**：
        $c$ 描述“看了多少”，$n$ 描述“没看到意味着什么”。
        模型允许 `COMPLETE + OPEN_WORLD`、`PARTIAL + CLOSED_WORLD` 等组合；
        这些组合不是矛盾，而是不同语义事实。

    3. **正向见证可以来自部分覆盖**：
        如果目标对象在已观测数据中被明确发现，`PARTIAL` 仍可能构成
        存在性命题的正向见证。是否能判为 TRUE 还取决于谓词语义与版本适用性。

    4. **负向证明需要完整覆盖与闭域同时成立**：
        记 $\operatorname{NegativeSufficient}(e,p,\chi)$ 表示证据 $e$
        足以支持命题 $p$ 在上下文 $\chi$ 下的否定方向，则

        \[
        \operatorname{NegativeSufficient}(e,p,\chi)
        \Rightarrow
        c=\mathrm{COMPLETE}
        \ \land\
        n=\mathrm{CLOSED\_WORLD}.
        \]

        这是**必要条件**，不是充分条件。即使两者都成立，仍需对象身份、
        谓词语义、解析正确性与版本适用性满足要求。

    5. **空结果不能自动变成 FALSE**：
        当 $c\neq\mathrm{COMPLETE}$ 或 $n\neq\mathrm{CLOSED\_WORLD}$ 时，
        “没有查到目标对象”只能支持 `UNKNOWN`，不能直接支持否定式断言。

    **特别不能混同的事**

    - `completeness` 不是 `negative_proof`：一个是覆盖范围，一个是闭域语义。
    - `PARTIAL` 不是“没有证据”；它仍可能提供局部正向见证。
    - `UNKNOWN` 不是 `PARTIAL`，也不是“覆盖一半”。
    - Coverage 充分不等于 Evidence 有效；Evidence 有效也不等于对任意 Claim 充分。
    - Coverage 不是 Claim 真值；它只限定证据能够支持到哪一步。

    **当前实现边界**

    本类只校验 `domain` 非空以及两个枚举字段的取值。以下内容不在模型内：

    - `domain` 的语法、解析与作用域规范化；
    - `domain` 与 Claim Scope / ObjectRef 的一致性；
    - `completeness` 与实际查询分页、截断情况的对应关系；
    - `negative_proof` 是否真的由 Schema/Checker 的闭域契约支持；
    - 缺失字段、截断位置与 Lineage；
    - 正向/负向证明条件的完整推导。

    因此，一个 `Coverage(COMPLETE, CLOSED_WORLD)` 实例本身只是声明，
    不是“已经证明覆盖完整”的证书。

    Attributes:
        domain: 观测作用域与语义描述 $D$，例如
            `CE/default/ipv4/loc_rib/exact-prefix`；必须非空。
        completeness: 覆盖完整度 $c$，取 `COMPLETE`、`PARTIAL` 或 `UNKNOWN`。
        negative_proof: 负向证明语义 $n$，取 `CLOSED_WORLD`、`OPEN_WORLD`
            或 `UNKNOWN`；与 `completeness` 是不同维度。
    """

    domain: str = Field(min_length=1)  # e.g. CE/default/ipv4/loc_rib/exact-prefix
    completeness: CoverageCompleteness
    negative_proof: NegativeProofStatus

    def can_prove_absence(self, requested_domain: str) -> bool:
        """判断当前 Coverage 声明能否证明指定域内对象不存在。

        Args:
            requested_domain: 待检验的目标对象域标识。

        Returns:
            满足完全覆盖且具备闭域假定时返回 True，否则返回 False。
        """
        return (
            self.domain == requested_domain
            and self.completeness is CoverageCompleteness.COMPLETE
            and self.negative_proof is NegativeProofStatus.CLOSED_WORLD
        )


class EvidenceRef(StrictModel):
    r"""指向某次观测中可复用证据片段及其适用条件的受控引用。

    **形式化定义**

    设：

    - $\Sigma$ 为字符串空间；
    - $\mathcal I_E\subseteq\Sigma^{+}$ 为 Evidence 标识符空间；
    - $\mathcal I_O\subseteq\Sigma^{+}$ 为 Observation 标识符空间；
    - $\mathcal K_{cov}$ 为 Coverage 空间；
    - $\mathcal A$ 为 VersionAnchor 空间。

    一个 Evidence 引用是四元组

    \[
    e=(\mathrm{eid},\mathrm{oid},\kappa_{cov},a)
    \in
    \mathcal I_E
    \times\mathcal I_O
    \times\mathcal K_{cov}
    \times\mathcal A,
    \]

    其中：

    - $\mathrm{eid}$ 是证据片段的稳定身份；
    - $\mathrm{oid}$ 是该片段来源的 Observation 身份；
    - $\kappa_{cov}$ 是该片段被声明的作用域、完整性与负向证明条件；
    - $a$ 是该片段的观测时间与版本锚点。

    设计文档中的完整证据上下文为

    \[
    \kappa=(\mathrm{Provenance},\mathrm{VersionAnchor},
    \mathrm{Coverage},\mathrm{Validity}),
    \]

    本类只显式承载 $\mathrm{VersionAnchor}$ 与 $\mathrm{Coverage}$，
    并通过 `observation_id` 提供到来源 Observation 的间接链接。
    它不包含内容选择器、完整 Provenance、Validity 或 Lineage。

    **符号约定**

    | 符号 | 含义 | 对应字段 |
    | --- | --- | --- |
    | $\mathrm{eid}$ | Evidence 片段身份 | `evidence_id` |
    | $\mathrm{oid}$ | 来源 Observation 身份 | `observation_id` |
    | $\kappa_{cov}$ | 作用域与覆盖条件 | `coverage` |
    | $a$ | 观测时间与版本锚点 | `version` |
    | $\mathrm{Provenance}$ | 设备、查询、解析器、Lineage 等来源信息 | 仅间接表达 |
    | $\mathrm{Validity}$ | 当前上下文中是否仍然有效 | 不在本对象内 |

    **不变量与语义**

    1. **身份非空**：$\mathrm{eid},\mathrm{oid}\in\Sigma^{+}$。

    2. **引用不是副本**：$e$ 指向 `ObservationRecord` 中的某个逻辑片段，
        不是原始回显的复制品，也不是完整 Observation 本身。

    3. **一次观测可以产生多个 EvidenceRef**：
        同一 `observation_id` 可以对应不同 `evidence_id`，分别指向配置片段、
        路由表片段或其他结构化字段。

    4. **一个 EvidenceRef 可以服务多个 Finding**：
        证据引用是共享的，不应为了让每个 Claim 拥有独立证据而复制原始文本。

    5. **身份分离**：
        $\mathrm{eid}$、$\mathrm{oid}$、`claim_id`、`finding_id` 是不同身份。
        `evidence_id` 不能冒充 Claim 身份，`observation_id` 也不能冒充 Evidence 身份。

    6. **引用存在不等于证据当前有效**：
        本对象不携带 `Validity`。即使 EvidenceRef 存在，也必须由 Ledger/Runtime
        判断它在目标上下文 $\chi$ 下是否仍然适用。

    **特别不能混同的事**

    - `EvidenceRef` 不是 `ObservationRecord`：前者是受控逻辑引用，后者是原始观测记录。
    - `evidence_id` 不是 `observation_id`；一个 Observation 可以派生多个 EvidenceRef。
    - `coverage` 与 `version` 描述的是被引用片段，不一定描述整个 Observation。
    - EvidenceRef 存在不表示读取或解析一定成功；执行状态属于 `ObservationRecord` / Gateway，
      不能因为存在引用就推断观测有效。
    - EvidenceRef 存在不表示任何 Claim 为 TRUE；它只表示“这里有一个可引用的证据片段”。
    - 证据有效不等于对特定 Claim 充分；充分性还取决于谓词、断言方向与 Coverage。

    **当前实现边界**

    **能力状态（T01 标注）：契约已存在，真实生产尚未接线。**

    - 本类目前**没有任何生产实例化点**：`Evidence` Ledger 落库的是
      `EvidenceRecord`（整条证据 + 结构化事实），`EvidenceRef` 只在文档与
      后续设计中被引用（`grep "EvidenceRef("` 仅命中本类定义）。
    - 从“一份配置回显”派生出“多条带位置/范围的引用”需要片段选择器
      （`ConfigPath` / 行范围 / AST 节点），属于 **T12（最小 EvidenceSpan）** 的范围。
    - **Step 2 / 2-0 的实测决定**：本类明确「不包含内容选择器」，因此**不用它**
      承载来源片段；片段选择器落在 `EvidenceRecord.source_span`（连同
      `source_config_digest`），`EvidenceRecord` 仍是 Ledger 中唯一的权威证据记录。
      本类继续保持轻量引用契约，不新增等价的 Source Reference 类型。
    - 因此在 T12 的生产实例化完成前，不得把 `EvidenceRef` 展示为可用能力，也不得
      以“已定义 EvidenceRef”推断“已支持多片段证据”；同理，2-0 落地了
      `source_span` 也**不等于** 2-c 已完成多 Evidence 派生（解释器仍是单元素产出）。

    本类只校验两个 ID 非空以及字段类型。以下内容不在模型内：

    - `observation_id` 是否真实存在（引用完整性）；
    - `evidence_id` 是否唯一，以及是否被复用于不同内容；
    - 片段选择器、文本范围、AST 节点或结构化字段路径；
    - 设备、查询、发起者、解析器版本与 Lineage；
    - 证据有效性 `VALID / INVALID`；
    - 与 Claim Scope、ObjectRef 或 EvaluationContext 的适用性检查；
    - 深度不可变与权威存储的一致性。

    因此，本类是一个**轻量证据引用契约**，不是完整的 L2 Evidence 对象；
    权威 Evidence Ledger 需要补齐上述元数据并执行引用完整性检查。

    Attributes:
        evidence_id: Evidence 片段身份 $\mathrm{eid}$，必须非空；
            同一身份不应指向不同内容或不同版本。
        observation_id: 来源 Observation 身份 $\mathrm{oid}$，必须非空；
            用于追溯原始观测与 Lineage。
        coverage: 该片段的作用域、完整性与负向证明条件 $\kappa_{cov}$。
        version: 该片段的观测时间与版本锚点 $a$。
    """

    evidence_id: str = Field(min_length=1)
    observation_id: str = Field(min_length=1)
    coverage: Coverage
    version: VersionAnchor


class ConfigPath(StrictModel):
    r"""一次配置观测中某个逻辑片段的来源定位（Step 2 / 2-0 冻结）。

    **它是什么**

    指向 `ObservationRecord` 原始回显里的一个片段，供人工复核与谱系追踪。
    它是**来源元数据**，不是事实本身，也不是 `Coverage`：
    `section` / `view` 描述「这份配置从哪个视图读来」，`blocks` 描述「这条语句
    位于哪些配置块之内」，都不参与事实身份。

    **为什么要有双行号**

    `line_start` / `line_end` 相对**剥离 banner 后的规范化配置正文**（解析器使用的
    行号）；`raw_line_start` / `raw_line_end` 相对**含 banner / 警告的原始 Observation
    输出**。只保留前者，人工复核时无法准确定位原始采集内容；只保留后者，解析器的
    块路径与行号又对不上。

    **恒定偏移不变量**

    \[
    \texttt{raw\_line\_start} - \texttt{line\_start}
    = \texttt{raw\_line\_end} - \texttt{line\_end}
    \]

    同一片段的 banner 偏移必须一致。这不只是格式约束：它**强制 2-a 在写入
    Snapshot 前把 banner / stderr 噪声与配置正文彻底分离并显式记录偏移**，
    而不是让"跳过前 N 行"这类脆弱规则渗进契约。若 Gateway 把警告混进正文中部，
    构造 `ConfigPath` 会直接失败，而不是产出一条定位不准的证据。

    **不变量**

    1. 两个行区间都非空且 1-based；
    2. 偏移恒定（见上）；
    3. `blocks` 是块头链原样保留（含 ASN / AFI / VRF），不在这里解释语义；
       语义上下文由 `ConfigContext` 承担，两者不重复维护。
    """

    blocks: tuple[str, ...]
    section: str = Field(min_length=1)
    view: str = Field(min_length=1)
    line_start: int = Field(ge=1)
    line_end: int = Field(ge=1)
    raw_line_start: int = Field(ge=1)
    raw_line_end: int = Field(ge=1)

    @model_validator(mode="after")
    def _line_ranges_are_consistent(self) -> "ConfigPath":
        if self.line_end < self.line_start or self.raw_line_end < self.raw_line_start:
            raise ValueError("ConfigPath line ranges must be non-empty")
        if self.raw_line_start - self.line_start != self.raw_line_end - self.line_end:
            raise ValueError("ConfigPath banner offset must be constant across the span")
        return self


class EvidenceRecord(StrictModel):
    r"""受版本、覆盖与来源上下文约束的结构化网络证据记录（L2 Evidence Record）。

    **形式化定义**

    设：

    - $\Sigma$ 为字符串空间，$\Sigma^{+}$ 为非空字符串集合；
    - $\mathcal I_E \subseteq \Sigma^{+}$ 为证据唯一标识空间；
    - $\mathcal I_O \subseteq \Sigma^{+}$ 为观测唯一标识空间；
    - $\mathcal I_C \subseteq \Sigma^{+}$ 为 Case 标识空间；
    - $\mathcal K_S \subseteq \Sigma^{+}$ 为证据主题键（Subject Key）空间；
    - $\mathcal D_{\mathrm{fact}}$ 为结构化网络事实字典空间；
    - $\mathcal C$ 为 `Coverage` 空间；
    - $\mathcal A$ 为 `VersionAnchor` 空间；
    - $\Omega$ 为 `EvidenceOrigin` 空间；
    - $\mathcal V$ 为版本标识字符串空间。

    一条证据记录是十三元组

    \[
    e = (\mathrm{eid}, \mathrm{oid}, \mathrm{cid}, k_{\mathrm{subj}}, \phi,
    \kappa_{\mathrm{cov}}, a, \omega, c_{\mathrm{op}},
    v_{\mathrm{parse}}, v_{\mathrm{model}}, \ell, \delta)
    \in \mathcal I_E \times \mathcal I_O \times \mathcal I_C \times \mathcal K_S
    \times \mathcal D_{\mathrm{fact}} \times \mathcal C \times \mathcal A
    \times \Omega \times (\Sigma^{+} \cup \{\bot\})
    \times \Sigma^{+} \times (\Sigma^{+} \cup \{\bot\})
    \times (\mathcal L \cup \{\bot\}) \times (\mathcal H \cup \{\bot\}),
    \]

    其中 $\mathcal L$ 为配置来源片段空间（`ConfigPath`），$\mathcal H$ 为配置内容
    摘要空间（`sha256:<64hex>`）。末尾两项是 **Step 2 / 2-0 新增的可选字段**：
    非配置证据取 $\bot$，历史记录反序列化后同样取 $\bot$，不重算、不重解释。

    其中：

    - $\mathrm{eid}$ 是稳定逻辑证据身份；
    - $\mathrm{oid}$ 指向生成该证据的原始观测记录，用于保留 Lineage；
    - $\mathrm{cid}$ 标识所属诊断 Case；
    - $k_{\mathrm{subj}}$ 为该证据断言的主体键（如规范化 JSON 序列化的目标设备、VRF、表和前缀）；
    - $\phi$ 是从原始回显中提取并规范化的原子网络事实
      （如 `{"prefix": "192.0.2.0/24", "present": true}`）；
    - $\kappa_{\mathrm{cov}}$ 为该事实的观测覆盖范围、完整度与负向证明条件；
    - $a$ 是采集该证据时的物理时间戳及设备配置/状态 Epoch；
    - $\omega$ 是证据的数据来源途径（运行状态、显式配置、默认值或意图推导）；
    - $c_{\mathrm{op}}$ 是产出并解释该事实的能力操作标识；$\bot$ 表示“没有能力指纹”；
    - $v_{\mathrm{parse}}$ 是提取该证据所使用的解析器版本；
    - $v_{\mathrm{model}}$ 是关联的语义模型版本（若适用）。

    **符号约定**

    | 符号 | 含义 | 对应字段 |
    |---|---|---|
    | $\mathrm{eid}$ | 逻辑证据唯一身份 | `evidence_id` |
    | $\mathrm{oid}$ | 源观测记录唯一身份 | `observation_id` |
    | $\mathrm{cid}$ | 所属 Case 身份 | `case_id` |
    | $k_{\mathrm{subj}}$ | 证据主体作用域键 | `subject_key` |
    | $\phi$ | 规范化事实属性映射 | `fact` |
    | $\kappa_{\mathrm{cov}}$ | 观测覆盖上下文 | `coverage` |
    | $a$ | 版本与时间锚点 | `version` |
    | $\omega$ | 证据数据来源类型 | `origin` |
    | $c_{\mathrm{op}}$ | 产出该事实的能力操作标识 | `capability` |
    | $v_{\mathrm{parse}}$ | 解析器版本 | `parser_version` |
    | $v_{\mathrm{model}}$ | 语义模型版本 | `semantic_model_version` |
    | $\ell$ | 配置来源片段定位（可选） | `source_span` |
    | $\delta$ | 配置内容摘要（可选） | `source_config_digest` |

    **不变量与关键语义**

    1. **证据与断言真值解耦（INV-04）**：
       `EvidenceRecord` 是经过解释与锚定的网络局部事实载荷，不是最终的
       `VerificationFinding`。它只声明“在某覆盖与版本下观察到了事实 $\phi$”，
       不直接向任何高层 `AtomicClaim` 签发 TRUE/FALSE。

    2. **单次原始回显，多条逻辑证据（Section 3.5）**：
       一次完整的网络采集（`ObservationRecord`）可以通过不同的提取规则
       生成多条独立的 `EvidenceRecord`（例如同时提取出接口状态证据与 VRRP 配置证据），
       它们共享相同的 `observation_id`。

    3. **Lineage 溯源与独立交叉验证约束（Section 3.5, INV-10）**：
       不同证据若具有相同的 `observation_id`，表明它们来源于同一次底层观测；
       诊断推理层（L4）在评估假设支持度时，必须保留 Lineage，
       不能将源于同一原始回显的多个证据误判为互相独立的物理交叉印证。

    4. **负向证明受覆盖闭域约束（INV-05）**：
       当 `fact` 表示某实体不存在（如 `{"present": false}`）时，
       该证据能够成立的前提是其 `coverage` 满足完全覆盖与闭域假定
       （`can_prove_absence(...) == True`），否则解释器只能签发未完成/未知状态。

    5. **配置来源是可选增强，不是第二套权威存储（Step 2 / 2-0）**：
       `source_span` / `source_config_digest` 只描述「这条事实从哪份配置、哪个片段
       来」，**不复制** `coverage` / `version` / `origin` / `capability` 等权威字段。
       一份 Observation 可以派生多条带不同 `source_span` 的 `EvidenceRecord`，
       它们共享 `observation_id`（不变量 2、3 的 Lineage 约束依然成立）。
       两者为 `None` 时表示「不是配置片段」，**不是**「与任意配置兼容」；
       组合配置材料前必须经过 `config_facts_can_be_combined`（`evidence/applicability.py`），
       不能因为字段存在就假定可组合。

    **特别不能混同的事**

    - `evidence_id` 不是 `observation_id`：一个 Observation 可以对应多个 Evidence 片段。
    - `EvidenceRecord` 不是 `VerificationFinding`：证据记录事实，
      Finding 记录 Checker 对特定 Claim 的裁决。
    - `fact` 不是自由推理文本：必须是由解析器规范化的键值结构化事实。
    - `subject_key` 不是模糊查询条件：必须是全局唯一且规范化的实体/域标识。
    - `capability` 不是 `evidence_id` 的一部分：`evidence_id` 里那个后缀是
      `evidence_kind`（用于构造稳定身份），不能反推出是哪个操作产出的。

    **能力指纹（`capability`）为什么必须记在证据上**

    `fact` 的键空间由产出它的能力定义，跨能力不可比较：一个能力的 `peers`
    是邻居列表，另一个能力的 `peers` 可能是对端策略引用。因此“这个字段是什么意思、
    能不能给人看”只有能力自己知道。

    在引入本字段之前，ContextPack 只能靠 `subject_key` 的首段（`BGP_ROUTE` /
    `BGP_PEER`）反推协议，于是每新增一种协议都要改 Case 层的展示逻辑——
    展示知识被错放在判定层。把操作标识记进证据后，Case 层只需
    `registry.get(record.capability)` 找到能力、调用能力自己的摘要接口，
    新增协议不再触碰 `case/context_pack.py`。

    `None` 的语义是**“没有指纹”**，不是“任意能力”：

    - 任何经 `ObservationInterpreter` 产出的证据都必须携带该字段；
    - 该字段引入之前已落库的旧记录（SQLite 以 JSON 载荷保存）反序列化后为 `None`；
    - 没有指纹时，消费方**不得猜字段**，只能退化为“类型 + 主体 + 来源 + 引用”
      这类不依赖协议的安全摘要，并显式记下未展示的条目数。

    **谱系与执行归属（P2-2 / P4）**

    `initiator` 与 `executor` 是 Provenance 四要素里发起者/操作者的显式字段
    （设计 3.3 节）。两者**不由证据解释器发明**：解释器只是从来源观测
    （`ObservationRecord`）原样搬入。它们的可信值由可信网关在一次观测的构造点
    绑定（`initiator` = Host/Runtime 身份，`executor` = 适配器身份），因此本字段：
    不能回答“这个证词是谁写的”（那是文本作者，不是观测执行者），
    只能回答“这条事实背后的原始观测是谁发起、谁执行的”。

    - `None` 表示未知（字段引入前的历史记录或未绑定路径），显式标记而不是猜测；
    - `initiator` 不是凭据，不参与权限判定；
    - 同一条观测派生的多条证据共享相同的 `initiator` / `executor`。

    **任务维度（P4 溯源粒度）**

    `task_ref` 记录这条证据所服务的**验证任务引用**（`assignment_ref` / Goal
    身份），由来源观测原样搬入（观测侧由签发请求的宿主/调用方标注，网关转发）。
    它是**结构性溯源元数据**，用于按任务粒度归集/过滤证据，不是身份声明、不作
    任何授权或可信判断依据。

    **当前实现边界**

    本模型负责结构化证据的 Schema 定义与字段有效性校验。以下逻辑由证据运行时保证：
    - `evidence_id` 在 Ledger 中的单调追加与冲突检测（`InMemoryEvidenceLedger.append_once`）；
    - 证据失效历史与重用适用性判定（`assess_applicability`）；
    - 观测引用完整性与解析规则合规性。

    Attributes:
        evidence_id: 证据片段唯一标识 $\mathrm{eid}$，必须非空。
        observation_id: 源原始观测标识 $\mathrm{oid}$，必须非空；用于谱系追踪。
        case_id: 所属 Case 标识 $\mathrm{cid}$，必须非空。
        subject_key: 规范化主体作用域键 $k_{\mathrm{subj}}$，必须非空。
        fact: 规范化网络事实属性字典 $\phi$。
        coverage: 覆盖范围、完整度与负向证明条件 $\kappa_{\mathrm{cov}}$。
        version: 采集时间与 Epoch 版本锚点 $a$。
        origin: 证据来源途径 $\omega$（`EvidenceOrigin`）。
        capability: 产出并解释该事实的能力操作标识 $c_{\mathrm{op}}$；
            `None` 表示没有能力指纹（字段引入前的旧记录或非能力路径构造），
            不等于“任何能力都可以解释它”。
        parser_version: 提取该证据的解析器版本 $v_{\mathrm{parse}}$，必须非空。
        semantic_model_version: 关联的语义模型版本 $v_{\mathrm{model}}$，可选。
        source_span: 配置来源片段定位 $\ell$；非配置证据与历史记录为 `None`。
        source_config_digest: 配置内容摘要 $\delta$，格式固定为
            `sha256:<64hex>`（规范化配置正文）；`None` 表示未声明，不是通配。
        initiator: 发起这条来源观测的受信任身份（由可信网关绑定）；
            `None` 表示未知。
        executor: 实际执行这条来源观测的适配器身份（由可信网关绑定）；
            `None` 表示未知。
        task_ref: 本条证据服务的验证任务引用（由来源观测原样搬入）；
            结构性溯源元数据，非授权依据。
    """

    evidence_id: str = Field(min_length=1)
    observation_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    subject_key: str = Field(min_length=1)
    fact: dict = Field(default_factory=dict)
    coverage: Coverage
    version: VersionAnchor
    origin: EvidenceOrigin
    capability: str | None = Field(default=None, min_length=1)
    parser_version: str = Field(min_length=1)
    semantic_model_version: str | None = Field(default=None, min_length=1)
    source_span: ConfigPath | None = None
    source_config_digest: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$"
    )
    initiator: str | None = Field(default=None, min_length=1)
    executor: str | None = Field(default=None, min_length=1)
    task_ref: str | None = Field(default=None, min_length=1)
