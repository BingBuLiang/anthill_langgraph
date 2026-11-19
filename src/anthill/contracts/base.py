from pydantic import BaseModel, ConfigDict


class StrictModel(BaseModel):
    r"""严格封闭、不可重绑定的领域记录基类。

    **形式化定义**

    对任意子类 $M$，记：

    - $F_M$：该子类声明的有限字段名集合；
    - $V_f$：字段 $f\in F_M$ 的类型值域；
    - $F^{\mathrm{req}}_M\subseteq F_M$：必填字段集合；
    - $\mathrm{Valid}_M$：由字段约束与 `model_validator` 共同定义的合法性谓词。

    构造器的输入是一个部分映射

    \[
    m_{\mathrm{in}}:F_M\rightharpoonup\bigcup_{f\in F_M}V_f,
    \qquad
    \operatorname{dom}(m_{\mathrm{in}})\subseteq F_M,
    \]

    其中 $m_{\mathrm{in}}(f)$ 是调用方为字段 $f$ 提供的值，
    $\operatorname{dom}(m_{\mathrm{in}})$ 是实际提供的字段集合。构造过程是部分函数

    \[
    \operatorname{Construct}_M(m_{\mathrm{in}})=
    \begin{cases}
    m, &
    F^{\mathrm{req}}_M\subseteq\operatorname{dom}(m_{\mathrm{in}})
    \ \land\ \operatorname{dom}(m_{\mathrm{in}})\subseteq F_M
    \ \land\ \mathrm{Valid}_M(m),\\[4pt]
    \bot, & \text{otherwise},
    \end{cases}
    \]

    其中 $\bot$ 表示构造失败并抛出校验异常，且 $m=\operatorname{Norm}_M(m_{\mathrm{in}})$。
    归一化后的实例 $m$ 满足

    \[
    \operatorname{dom}(m)=F_M,
    \qquad
    m(f)=
    \begin{cases}
    m_{\mathrm{in}}(f), & f\in\operatorname{dom}(m_{\mathrm{in}}),\\
    \operatorname{Default}_M(f), & \text{otherwise}.
    \end{cases}
    \]

    也就是说：**输入可以是部分的，实例是定义在全部字段上的总函数；缺省字段由默认值补全，
    未声明字段直接拒绝。**

    **符号约定**

    | 符号 | 含义 |
    | --- | --- |
    | $F_M$ | 子类 $M$ 声明的有限字段集合 |
    | $V_f$ | 字段 $f$ 的类型值域 |
    | $F^{\mathrm{req}}_M$ | 必填字段集合 |
    | $\operatorname{dom}(m)$ | 映射 $m$ 的定义域，即实际出现的字段集合 |
    | $\operatorname{Default}_M(f)$ | 字段 $f$ 的默认值或 `default_factory` 生成值 |
    | $\operatorname{Norm}_M(m_{\mathrm{in}})$ | 用默认值补全缺省字段后的归一化记录 |
    | $\mathrm{Valid}_M(m)$ | 字段级与模型级校验共同定义的合法性谓词 |
    | $\bot$ | 构造失败，不对应任何合法实例 |
    | $m[f\mapsto v]$ | 将字段 $f$ 的值替换为 $v$ 后得到的新记录 |

    **不变量**

    1. **封闭模式**：未声明字段不能被携带。

        \[
        \operatorname{dom}(m_{\mathrm{in}})\subseteq F_M.
        \]

        这对应 `extra="forbid"`：LLM 多输出的未定义字段必须使构造失败，
        不能被静默吞掉。

    2. **必填字段完整**：

        \[
        F^{\mathrm{req}}_M\subseteq\operatorname{dom}(m_{\mathrm{in}}).
        \]

    3. **类型与约束合法**：

        \[
        \forall f\in F_M:\ m(f)\in V_f,
        \qquad
        \mathrm{Valid}_M(m)=\mathrm{true}.
        \]

    4. **值语义**：对同一模式 $M$ 的两个实例 $m_1,m_2$，

        \[
        m_1=m_2
        \iff
        \forall f\in F_M:\ m_1(f)=m_2(f).
        \]

        字段值完全相同的实例在语义上不可区分。若需要跨进程、跨版本追踪同一内容，
        可另行定义规范编码 $\operatorname{Canon}(m)$ 与内容哈希
        $H(\operatorname{Canon}(m))$；哈希标识的是内容，不是 Case、Claim 或 Evidence 的身份。

    5. **浅不可重绑定**：不存在合法的字段重新赋值

        \[
        m.f\leftarrow v,
        \]

        状态变化只能通过构造新记录表达：

        \[
        m'=m[f\mapsto v],
        \qquad
        m'(g)=m(g)\quad(g\neq f),
        \]

        且仅当 $v\in V_f$ 与 $\mathrm{Valid}_M(m')$ 同时成立时，$m'$ 才是合法实例。
        注意：Pydantic 的 `model_copy(update=...)` 不会重新执行字段校验；
        若用它生成新版本，必须自行保证上述条件。

        但必须区分：

        \[
        \mathrm{frozen}\;\not\Rightarrow\;\mathrm{DeepImmutable}.
        \]

        `frozen=True` 只禁止字段重绑定，**不保证嵌套 `dict/list/set` 深度不可变**。
        若 $V_f$ 是可变容器，仍可对 $m(f)$ 做原地修改。权威存储应通过拷贝、受控构造、
        内容哈希（用于检测变更）或真正不可变容器防止内部篡改；
        状态变化通过**新版本对象与业务事件**表达。

    6. **默认值新鲜性**：对 `default_factory` 生成的字段，每次构造都产生新的容器对象，
        避免共享可变默认值。数学上可理解为

        \[
        \operatorname{Default}_M(f)=\operatorname{gen}_f(),
        \]

        其中 $\operatorname{gen}_f$ 每次调用都返回与已有实例不共享引用的新值。

    7. **可选版本不等于全版本兼容**：版本字段允许取 `None`，但

        \[
        \operatorname{Version}(x)=\mathrm{None}
        \;\not\Rightarrow\;
        \forall y:\operatorname{Compatible}(x,y).
        \]

        `None` 只表示“未声明版本”，不是“与一切版本兼容”。

    **时间与版本约定**

    - 时间字段应使用带时区的时间类型（Pydantic `AwareDatetime`），以保证时间值包含明确的
      时区偏移，而不是无时区的本地时间。
    - 版本字段可以为 `None`，但使用方必须把 `None` 当作未知或不适用处理，不能当作通配符。
    - 本基类未设置 `strict=True`，Pydantic 的常规类型转换规则仍然适用；
      若某个子类需要严格的类型匹配，应在该子类中显式配置 `strict=True`。

    **当前实现边界**

    本类只提供“封闭 + 字段级不可重绑定”的基础语义。以下更强保证需要由具体领域对象或运行时补充：

    - 深度不可变；
    - 跨字段状态转移合法性；
    - 内容哈希与规范编码；
    - 版本兼容性判定；
    - 嵌套容器的防御性拷贝。

    这些约束一旦需要，应显式建模为字段校验、领域不变量或单独的权威提交操作，
    不能仅依赖 `frozen=True`。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
