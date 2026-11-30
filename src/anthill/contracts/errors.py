class DomainError(Exception):
    """Known, safe-to-report domain failure."""


class ContractViolation(DomainError):
    pass


class PermissionDenied(DomainError):
    pass


class CliCommandDenied(PermissionDenied):
    """CLI 准入拒绝，保留 Host 决定的可执行命令目录。"""

    def __init__(self, *, code: str, reason: str, device: str, allowed_commands: tuple[str, ...] = ()) -> None:
        self.code = code
        self.reason = reason
        self.device = device
        self.allowed_commands = allowed_commands
        super().__init__(f"{code}: {reason}")


class BudgetExceeded(DomainError):
    pass


class UnsupportedCapability(DomainError):
    pass


class ObservationProcessingError(DomainError):
    r"""原始观测数据解析或结构化解释失败异常。

    **形式化定义**

    设：

    - $o \in \mathcal O$ 为待处理的 `ObservationRecord`；
    - $\mathrm{oid} = o.\mathrm{observation\_id}$ 为其唯一标识；
    - $R$ 为解析失败的明确原因字符串。

    当 L2 证据解释器（`ObservationInterpreter`）尝试将已成功执行的观测记录
    转换为结构化 `EvidenceRecord` 时，若观测载荷格式损坏、字段不符合操作 Schema、
    或超出请求的作用域范围，抛出此异常。

    **语义与不变量（INV-04）**

    1. **网关执行错误与解析错误分离**：
       工具层网络超时、未授权或命令失败由网关记录为相应状态的 `ObservationRecord`；
       本异常仅在观测记录本身无法被合法解析器解释为网络数据（如数据损坏、契约不匹配）时抛出。
    2. **绝不冒充语义真值**：
       抛出此异常表示“取证处理中断”，上层逻辑绝对不能将其解释为任何 Claim 为 FALSE
       或对象不存在。

    Attributes:
        observation_id: 发生解析失败的源观测标识 $\mathrm{oid}$。
        reason: 具体的解析或处理失败原因说明。
    """

    def __init__(self, observation_id: str, reason: str) -> None:
        self.observation_id = observation_id
        self.reason = reason
        super().__init__(f"{observation_id}: {reason}")


class TaskInterpretationError(ContractViolation):
    r"""Question 无法解释为可执行的诊断任务。

    典型情形是用户只给出了输出格式、设备限制或背景描述，却没有报告任何可识别的
    异常行为。此时不能凭空构造诊断目标 $g$：

    \[
    \operatorname{InterpretTask}(u)=(\hat g,\hat\pi_u,\hat\omega,\hat\eta)
    \ \Rightarrow\
    |\hat g.\mathrm{symptoms}|\ge1.
    \]

    该异常属于任务解析不完整，不是诊断失败，也不是任何假设被证伪。
    """

    code = "TASK_INTERPRETATION_INCOMPLETE"


class InvalidClaim(ContractViolation):
    r"""原子断言输入契约校验失败异常（L3 Validate 门禁拦截）。

    **形式化定义**

    设输入的原子命题为 $p = (\psi, x, a, \sigma, \epsilon)$。
    在 L3 确定性验证运行时流水线的第一阶段（Pipeline Stage 1: Validate），
    若出现以下任一违背 Predicate Schema（$\mathcal S_P$）或 Object Schema（$\mathcal S_O$）的情况：

    1. 谓词未注册：$\psi \notin \mathcal S_P$；
    2. 谓词不适用于该对象类型：$x.\tau \notin \operatorname{SubjectTypes}(\psi)$；
    3. 参数不符合 Schema：$a$ 无法通过 $\operatorname{ArgsModel}(\psi)$ 的类型校验；
    4. 属性或取值不合法：例如断言对象的属性未在 $\mathcal S_O$ 中声明，
       或其预期值不在属性合法值域内。

    则判定命题非法并抛出本异常。

    **不变量与关键原则（Section 4.6 & INV-04）**

    1. **输入契约错误而非验证真值**：
       命题非法是上层推理/LLM 提出的语法或语义契约错误，**绝对不能**被包装或降级为
       `VerificationFinding(TruthValue.UNKNOWN)` 或 `TruthValue.FALSE`。
       必须直接向上层报错反馈（附带明确的错误码 `INVALID_CLAIM` 与原因），促使 Agent 修正命题。
    2. **证据前置安全**：
       本校验纯粹基于 Schema 规则在本地内存执行，不检索任何物理证据（Evidence），
       亦不消耗实际网络查询预算或 Checker 计算资源。

    Attributes:
        reason: 校验失败的具体技术原因说明。
        code: 固定错误码 `"INVALID_CLAIM"`。
    """

    code = "INVALID_CLAIM"

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"{self.code}: {reason}")
