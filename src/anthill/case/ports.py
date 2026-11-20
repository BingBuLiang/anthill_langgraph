from typing import Protocol

from anthill.contracts.case import CaseRecord
from anthill.contracts.commands import CaseRunResult, StartDiagnosisCommand


class DiagnosisApplication(Protocol):
    r"""启动一次诊断的用例端口（入口只依赖此接口）。

    `StartDiagnosisCommand` 表达“希望启动诊断”的请求，`CaseRunResult` 表达
    **Host 已经认可**的运行结果。入口（CLI、API、批量脚本）都只调用
    `start()`，不直接读设备、跑模型或写证据账本。

    **不变量**

    1. **请求不是授权**：实现必须在可信清单内校验
       `requested_read_devices`，再创建 `TaskContract`。
    2. **失败不留半成品**：授权、配置或连接校验失败时，不创建 Case 记录，
       直接抛出领域异常由入口报告。
    3. **结果来自已提交状态**：`CaseRunResult.status` 只能是实现真正写入的
       生命周期状态，不能猜测或提前标记完成。
    """

    async def start(self, command: StartDiagnosisCommand) -> CaseRunResult: ...


class CaseRepository(Protocol):
    r"""`CaseRecord` 的权威持久化端口。

    **形式化定义**

    设：

    - $\mathcal I_{\mathrm{case}}$ 为 Case 标识符空间；
    - $\mathcal C$ 为合法 `CaseRecord` 空间；
    - $\mathcal R_{\mathrm{repo}}:\mathcal I_{\mathrm{case}}\rightharpoonup\mathcal C$
      为当前权威记录映射。

    端口支持三种操作：

    \[
    \operatorname{Get}:\mathcal I_{\mathrm{case}}\rightharpoonup\mathcal C,
    \qquad
    \operatorname{Create}:\mathcal C\rightharpoonup\mathbf 1,
    \qquad
    \operatorname{Replace}:\mathcal C\times\mathbb N_0\rightharpoonup\mathbf 1.
    \]

    其中：

    - `get(c)` 返回 $\mathcal R_{\mathrm{repo}}(c)$；
    - `create(C)` 仅在 $c\notin\operatorname{dom}(\mathcal R_{\mathrm{repo}})$ 时
      建立初始记录；
    - `replace(C',n)` 执行乐观并发更新：调用方读到修订号 $n$，
      提交的新记录必须满足
      $C'.\mathrm{revision}=n+1$，并以原子方式替换旧记录。

    **不变量**

    1. **身份稳定**：同一 Case 的所有修订共享 `case_id`。

    2. **创建只发生一次**：

        \[
        \operatorname{Create}(C)
        \ \Rightarrow\
        C.\mathrm{revision}=0
        \ \land\
        C.\mathrm{status}=\mathrm{CREATED}.
        \]

    3. **修订单调**：

        \[
        \operatorname{Replace}(C',n)
        \ \Rightarrow\
        C'.\mathrm{revision}=n+1.
        \]

    4. **任务冻结**：替换前后的 `task` 必须相等；运行期不得通过仓储
       静默扩大授权、读取范围或故障排除范围。

    5. **比较并交换**：若当前权威修订号不是 $n$，`replace` 必须失败，
       不能覆盖其他写入者的新版本。

    6. **读取一致**：`get` 返回某个完整修订，而不是字段级混合快照。

    **特别不能混同的事**

    - `expected_revision` 不是新记录的 `revision`；前者是调用方读到的旧版本，
      后者应为前者加一。
    - 仓储只负责持久化与并发控制，不判断 `CaseStatus` 转移是否合法；
      生命周期校验属于 Host/Case Runtime。
    - 仓储不是 Evidence Ledger，不保存 Claim、Finding、Evidence 或推理图。
    - `CaseRecord` 的 `frozen=True` 是浅冻结；实现应返回防御性拷贝，
      不能把内部可变容器直接暴露给调用方。

    **当前实现边界**

    本协议只声明端口，不提供存储实现。以下保证必须由具体适配器完成：

    - 原子创建与原子比较并交换；
    - 唯一性与修订号约束；
    - 事务、持久化、崩溃恢复与并发控制；
    - 读取一致性、防御性拷贝与序列化；
    - 多进程/多实例下的锁或数据库级冲突检测。

    具体实现可以使用内存、SQLite 或其他后端，但不得削弱上述语义。
    """

    def get(self, case_id: str) -> CaseRecord:
        """读取 Case 的当前权威记录。

        Args:
            case_id: 要读取的 Case 身份。

        Returns:
            当前权威修订的 `CaseRecord`；实现应返回防御性拷贝。

        Raises:
            KeyError: 指定 `case_id` 不存在。
        """
        ...

    def create(self, case: CaseRecord) -> None:
        """原子创建一条新的 Case 记录。

        仅当 `case.case_id` 尚不存在时成功。实现应要求初始记录满足
        `case.revision == 0` 且 `case.status == CaseStatus.CREATED`。

        Args:
            case: 要创建的初始 Case 记录。

        Raises:
            ContractViolation: Case 已存在、修订号不为零、初始状态非法，
                或记录违反仓储不变量。
        """
        ...

    def replace(self, case: CaseRecord, expected_revision: int) -> None:
        """以比较并交换方式替换 Case 的当前权威记录。

        调用方应已经读取修订号 `expected_revision`。实现必须原子检查
        当前权威修订号是否仍等于该值，并要求
        `case.revision == expected_revision + 1`；同时保持 `case_id`
        与 `task` 不变。

        Args:
            case: 新的完整 Case 记录。
            expected_revision: 调用方读取到的旧修订号；必须非负。

        Raises:
            KeyError: Case 不存在。
            ContractViolation: `expected_revision` 为负、修订号不匹配、
                新旧 `case_id` 不同、`task` 被替换、`case.revision` 不等于
                `expected_revision + 1`，或违反其他仓储不变量。
        """
        ...
