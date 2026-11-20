from typing import Protocol, runtime_checkable

from anthill.contracts.network import ReadRequest
from anthill.contracts.observations import ObservationRecord


@runtime_checkable
class ReadGateway(Protocol):
    r"""只读网络数据采集网关端口（L2 Evidence Gateway）。

    **形式化定义**

    设：

    - $\mathcal Q$ 为合法的 `ReadRequest` 空间；
    - $\mathcal O$ 为合法的 `ObservationRecord` 空间；
    - $\operatorname{read}: \mathcal Q \to \mathcal O$ 为异步只读采集映射。

    网关负责执行授权的网络只读查询，记录原始观测并返回结构化的 `ObservationRecord`。

    **不变量与关键语义**

    1. **只读保证（Read-Only Safety）**：
       网关只执行无副作用的只读采集操作（如 CLI show、RESTCONF GET、gNMI Get/Subscribe 等），
       绝对不得执行配置修改或状态写入。

    2. **物理异常与语义事实解耦（INV-04）**：
       网关执行超时（`TIMED_OUT`）、未授权（`PERMISSION_DENIED`）或网络不可达（`FAILED`）
       属于工具执行层状态，绝不能被上层诊断逻辑解释为“没有路由”或“对象不存在”。

    3. **可追溯性与完整原始记录**：
       返回的 `ObservationRecord` 必须包含完整原始回显，供后续提取 `EvidenceRef` 与 `EvidenceSpan`。
    """

    async def read(self, request: ReadRequest) -> ObservationRecord:
        """异步执行一次只读网络查询。

        Args:
            request: 查询请求描述，包含设备、操作、作用域及参数。

        Returns:
            采集输出记录 `ObservationRecord`，包含原始 payload 及执行状态。

        Raises:
            PermissionDenied: 当请求涉及未授权设备时（由权限门禁抛出）。
            BudgetExceeded: 当网络读取次数超出预算限额时。
        """
        ...
