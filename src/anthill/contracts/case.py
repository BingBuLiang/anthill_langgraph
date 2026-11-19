from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import CaseStatus


class TaskContract(StrictModel):
    r"""Case 初始化时冻结的任务契约。

    **形式化定义**

    设：

    - $\mathcal D$ 为设备标识符全集；
    - $\mathcal X$ 为可诊断对象标识符全集，且 $\mathcal D\subseteq\mathcal X$；
    - $\Sigma$ 为字符串空间，$\Sigma^{+}$ 为非空字符串集合；
    - $S_0=(s_1,\dots,s_m)\in\mathcal X^{*}$ 为种子对象的有序序列；
    - $R\subseteq\mathcal D$ 为声明可读设备集合；
    - $D_{\mathrm{read}}\subseteq\mathcal D$ 为显式拒绝读取设备集合；
    - $E\subseteq\mathcal D$ 为排除故障定位目标集合。

    本类表示的冻结契约是五元组

    \[
    K=(u,S_0,R,D_{\mathrm{read}},E),
    \]

    其中 $u$ 是用户故障叙述，$S_0$ 是初始调查种子，
    $(R,D_{\mathrm{read}},E)$ 是任务策略中与读取和故障排除有关的部分。

    设计文档把完整任务视图写成

    \[
    K_t=(K^{\mathrm{core}},\rho_t),
    \qquad
    K^{\mathrm{core}}=(g,\pi,\omega,\eta),
    \]

    其中 $g$ 是诊断目标，$\pi$ 是调查策略，$\omega$ 是输出规格，
    $\eta$ 是报告上下文与假设，$\rho_t$ 是动态调查范围。本类是
    $K^{\mathrm{core}}$ 的一个可执行投影：

    \[
    g=\operatorname{Goal}(u),
    \]

    且 $\pi$ 中的读取与故障排除部分由 $(R,D_{\mathrm{read}},E)$ 实现。
    当前类不承载 $\omega$、$\eta$ 与动态的 $\rho_t$。因此本对象是**冻结的核心契约**，
    不是完整的 $K_t$；动态范围必须由 L1/Scoping 的独立状态维护。当前实现对应的投影视图为

    \[
    K_t^{(\mathrm{impl})}=(K,\rho_t),
    \]

    它省略了 $\omega$ 与 $\eta$。

    这样区分是为了保证：Agent 可以在授权内调整“查哪里”，但不能因为调查需要而自行修改
    “允许读哪里、哪里不能定为故障”。

    **符号约定**

    | 符号 | 含义 | 对应字段 |
    | --- | --- | --- |
    | $u$ | 用户故障叙述/问题 | `question` |
    | $g$ | 由 $u$ 解析出的诊断目标 | 无独立字段，$g=\operatorname{Goal}(u)$ |
    | $S_0$ | 种子对象的有序序列 | `scope_seeds` |
    | $R$ | 声明可读设备集合 | `readable_devices` |
    | $D_{\mathrm{read}}$ | 显式拒绝读取设备集合 | `denied_read_devices` |
    | $E$ | 排除故障定位目标集合 | `excluded_fault_targets` |
    | $\rho_t$ | 动态调查范围 | 不在本对象内 |
    | $\pi$ | 调查策略 | 由 $(R,D_{\mathrm{read}},E)$ 部分实现 |

    **不变量**

    1. **问题叙述非空**：

        \[
        u\in\Sigma^{+}
        \quad\Longleftrightarrow\quad
        |u|\ge1.
        \]

    2. **可读集合非空**：

        \[
        R\neq\varnothing
        \quad\Longleftrightarrow\quad
        |R|\ge1.
        \]

        没有任何可读设备的任务不可执行。若确实无法读取任何设备，应由上层在 Case 初始化阶段
        拒绝该任务，并显式记录阻塞原因，而不是构造空授权契约。

    3. **读取策略无冲突**：

        \[
        R\cap D_{\mathrm{read}}=\varnothing.
        \]

        该不变量由 `model_validator` 强制。若同一设备同时出现在允许与拒绝集合中，
        契约被视为非法，而不是按某个优先级静默裁决。

    4. **读取许可**：

        \[
        \operatorname{CanRead}(d,K)
        \iff
        d\in R\ \land\ d\notin D_{\mathrm{read}}.
        \]

        在不变量 3 下，右式等价于 $d\in R$。实际查询还需要满足工具能力、操作级授权与当前范围：

        \[
        \operatorname{Admissible}(q,K,\rho_t)
        \iff
        \operatorname{Capable}(q)
        \land
        \operatorname{Target}(q)\in R
        \land
        \operatorname{Target}(q)\notin D_{\mathrm{read}}
        \land
        \operatorname{Target}(q)\in\rho_t.
        \]

    5. **故障目标资格**：

        \[
        \operatorname{FaultTargetAllowed}(t,K)
        \iff
        t\notin E.
        \]

        这是“允许把 $t$ 作为故障定位目标”的**必要条件**，不是充分条件；
        它不表示 $t$ 已经故障，也不表示其他设备一定正常。

    6. **种子是起点而不是结论**：

        \[
        S_0=(s_1,\dots,s_m),
        \qquad
        \operatorname{Set}(S_0)=\{s_1,\dots,s_m\}.
        \]

        $S_0$ 只用于启动 Scoping：

        \[
        \rho_0
        =\operatorname{Scope}_{\rho}(K,\widehat T_0,\mathcal E_0,\mathcal Q_0),
        \]

        其中 $\operatorname{Scope}_{\rho}$ 表示 Scoping 输出的调查范围分量。
        正常语义下应有 $\operatorname{Set}(S_0)\subseteq\rho_0$，但本类不强制该关系，
        因为 $\rho_0$ 由 L1 运行时生成。顺序 $s_1,\dots,s_m$ 可作为探索优先级；
        数学语义只依赖 $\operatorname{Set}(S_0)$，重复项不增加信息。

    7. **冻结性**：

        \[
        K\ \text{在 Case 生命周期内保持不变}.
        \]

        本类 `frozen=True`，不提供修改 $R,D_{\mathrm{read}},E$ 的合法操作。
        需要变更任务策略时，应创建新的契约并经过 Host 授权，
        而不是把它当作动态 Scope 原地修改。

    **特别不能混同的事**

    - `excluded_fault_targets` 与 `denied_read_devices` 是不同维度：

        \[
        t\in E \not\Rightarrow t\in D_{\mathrm{read}},
        \qquad
        t\in D_{\mathrm{read}} \not\Rightarrow t\in E.
        \]

        “不要在该设备上找故障”不等于“禁止读取该设备”；反过来，“禁止读取”也不自动等于
        “排除其故障可能”。语义不明确时应采取保守策略，并由 Host 给出实际约束。

    - `scope_seeds` 不是候选根因集合。种子只是调查入口；把种子直接当作故障假设，
      会违反“报告线索不等于已验证事实”的边界。

    - `readable_devices` 不是工具能力集合。设备可读只说明授权允许，
      实际查询还必须满足工具能力、参数契约与覆盖条件。

    - `question` 不是 Evidence。用户叙述是 $u$；只有经过查询与 L2 处理后的内容，
      才可能成为 Evidence。

    **当前实现边界**

    本类只强制字段类型、非空约束与 $R\cap D_{\mathrm{read}}=\varnothing$。
    以下关系属于运行时或设计契约，不由 Pydantic 模型自动强制：

    - $\operatorname{Set}(S_0)\subseteq\rho_0$；
    - 查询级授权与工具能力；
    - 设备排除对最终结论的约束；
    - 任务契约在 Case 生命周期内不被替换。

    此外，`frozen=True` 是浅冻结：`scope_seeds`、`readable_devices` 等容器字段仍可能被原地修改。
    权威存储必须做防御性拷贝，不能把同一个 `TaskContract` 实例直接共享给不可信调用方。

    这些约束应由 Host/Case Runtime、Scoping 与决策提交逻辑共同保证。

    Attributes:
        question: 用户故障叙述 $u$，必须非空；属于报告线索，不是已验证事实。
        scope_seeds: 种子对象的有序序列 $S_0$；为空表示没有预置种子，
            由 Scoping 从 $u$ 中提取。
        readable_devices: 声明可读设备集合 $R$，至少包含一个设备。
        denied_read_devices: 显式拒绝读取设备集合 $D_{\mathrm{read}}$，
            必须与 $R$ 不相交。
        excluded_fault_targets: 排除作为故障定位目标的设备集合 $E$；
            不表示禁止读取。
    """

    question: str = Field(min_length=1)
    scope_seeds: list[str] = Field(default_factory=list)
    readable_devices: set[str] = Field(min_length=1)
    denied_read_devices: set[str] = Field(default_factory=set)
    excluded_fault_targets: set[str] = Field(default_factory=set)

    @model_validator(mode="after")
    def check_authority(self) -> "TaskContract":
        if self.readable_devices & self.denied_read_devices:
            raise ValueError("readable_devices overlaps denied_read_devices")
        return self


class CaseRecord(StrictModel):
    r"""根因分析任务（Case）的权威状态记录。

    **形式化定义**

    设：

    - $\mathcal I_{\mathrm{case}}\subseteq\Sigma^{+}$ 为 Case 标识符空间；
    - $\mathcal S_{\mathrm{case}}
      =\{\mathrm{CREATED},\mathrm{RUNNING},\mathrm{COMPLETED},
      \mathrm{ABSTAINED},\mathrm{FAILED}\}$ 为 Case 状态空间；
    - $\mathcal K$ 为 `TaskContract` 的取值空间；
    - $\mathcal C$ 为所有合法 Case 记录的集合；
    - $\mathbb N_0=\{0,1,2,\dots\}$ 为非负整数集合。

    一个 Case 记录是四元组

    \[
    C=(c,\sigma,K,n)\in
    \mathcal I_{\mathrm{case}}
    \times\mathcal S_{\mathrm{case}}
    \times\mathcal K
    \times\mathbb N_0,
    \]

    其中：

    - $c$ 是 Case 身份；
    - $\sigma$ 是 Case 级生命周期状态；
    - $K$ 是冻结的任务契约；
    - $n$ 是权威状态修订号。

    初始记录为

    \[
    C_0=(c,\mathrm{CREATED},K,0).
    \]

    一次权威状态提交是部分函数

    \[
    \operatorname{Commit}:\mathcal C\times\Delta\rightharpoonup\mathcal C,
    \qquad
    \operatorname{Commit}(C,\delta)=C',
    \]

    满足

    \[
    C'=(c,\sigma',K',n+1),
    \qquad
    (\sigma,\sigma')\in T,
    \qquad
    K'=K,
    \]

    其中 $\Delta$ 是权威状态变更事件空间，$T$ 是允许的状态转移关系。记

    \[
    C\to C'
    \iff
    \exists\delta\in\Delta:\ \operatorname{Commit}(C,\delta)=C'.
    \]

    **状态转移**

    \[
    T=
    \{(\mathrm{CREATED},\mathrm{RUNNING}),
    (\mathrm{CREATED},\mathrm{FAILED}),
    (\mathrm{RUNNING},\mathrm{COMPLETED}),
    (\mathrm{RUNNING},\mathrm{ABSTAINED}),
    (\mathrm{RUNNING},\mathrm{FAILED})\}
    \cup
    \{(\sigma,\sigma)\mid\sigma\in\mathcal S_{\mathrm{case}}\}.
    \]

    自反边表示“状态不变、但其他权威内容被提交”的修订。终态集合为

    \[
    \mathcal S_{\mathrm{final}}
    =\{\mathrm{COMPLETED},\mathrm{ABSTAINED},\mathrm{FAILED}\}.
    \]

    终态没有非自反出边：

    \[
    \sigma\in\mathcal S_{\mathrm{final}}
    \Rightarrow
    \nexists\sigma'\in\mathcal S_{\mathrm{case}}:\
    \sigma'\neq\sigma\ \land\ (\sigma,\sigma')\in T.
    \]

    该转移关系是设计约定；当前 Pydantic 模型只校验枚举取值，
    不自动执行转移合法性。其中 $\mathrm{CREATED}\to\mathrm{FAILED}$
    表示初始化或框架故障，不表示任何诊断假设被证伪。

    **不变量**

    1. **身份稳定**：同一 Case 的所有修订共享 $c$。

        \[
        C=(c,\dots)\ \land\ C'=(c',\dots)\ \land\ C\to C'
        \Rightarrow c'=c.
        \]

    2. **修订严格递增**：每次权威提交使修订号加一。

        \[
        C\to C'\Rightarrow n'=n+1.
        \]

        没有权威提交时 $n'=n$。$n$ 不是物理时间，也不是网络状态版本。

    3. **任务冻结**：

        \[
        C\to C'\Rightarrow K'=K.
        \]

        运行期不得静默扩大授权、读取范围或故障排除范围。

    4. **状态合法**：

        \[
        \sigma\in\mathcal S_{\mathrm{case}},
        \qquad
        (\sigma,\sigma')\in T.
        \]

    5. **终态稳定**：终态不允许再迁移到其他状态。

    6. **Case 状态与假设状态分离**：记 $\mathcal S_{\mathrm{hyp}}$ 为
        `HypothesisStatus` 的状态集合，$\mathcal H$ 为当前 Case 的假设集合。
        Case 状态空间与 Hypothesis 状态空间不同：

        \[
        \mathcal S_{\mathrm{case}}\cap\mathcal S_{\mathrm{hyp}}=\varnothing.
        \]

        特别地，失败状态本身不构成证伪：

        \[
        \forall h\in\mathcal H:\
        \neg\operatorname{Refutes}(\mathrm{FAILED},h),
        \]

        其中 $\operatorname{Refutes}(s,h)$ 表示“状态 $s$ 本身构成对假设 $h$ 的证伪依据”。
        因此：

        - `FAILED` 只表示任务执行遭遇不可恢复异常，不表示任何假设被证伪；
        - `COMPLETED` 只表示已提交诊断结论，不表示所有假设为 `TRUE`；
        - `ABSTAINED` 只表示没有形成足够可信的最终结论，不表示所有假设为 `FALSE`。

    **与诊断状态 $D_t$ 的关系**

    本记录是 Case 的**权威外壳**，不是完整诊断状态。设计文档中的逻辑状态

    \[
    D_t=(\mathcal H_t,\mathcal P_t,\mathcal E_t,\mathcal F_t,
    \mathcal U_t,G_t^D,\rho_t,B_t)
    \]

    由 Reasoning State、Evidence Ledger、图投影等分别维护；$C$ 不复制这些内容，
    也不成为第二个真值库。Case 状态只回答“这个任务处于什么生命周期、
    以什么契约运行、当前权威修订号是多少”。

    **当前实现边界**

    本类只强制字段类型、`case_id` 非空、`revision >= 0` 与状态枚举取值。
    以下关系属于 Host/Case Runtime 的设计契约，不由 Pydantic 模型自动强制：

    - 状态转移 $T$ 的合法性；
    - 同一 $c$ 的修订号单调性；
    - 任务契约 $K$ 在运行期不被替换；
    - 任务契约及其嵌套容器的深度不可变；
    - 终态之后不再接受新的权威提交。

    因此，直接构造一个 `CaseRecord` 并不能证明该 Case 的生命周期是合法的；
    权威提交必须经过 Case Runtime。

    Attributes:
        case_id: Case 身份 $c$，非空；在运行时内唯一标识该 Case，
            同一 Case 的不同修订共享该值。
        status: Case 生命周期状态 $\sigma$，默认 $\mathrm{CREATED}$。
        task: 冻结的任务契约 $K$。
        revision: 权威状态修订号 $n$，默认 $0$；每次权威提交严格加一。
    """

    case_id: str = Field(min_length=1)
    status: CaseStatus = CaseStatus.CREATED
    task: TaskContract
    revision: int = Field(default=0, ge=0)
