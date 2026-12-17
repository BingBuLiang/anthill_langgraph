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
