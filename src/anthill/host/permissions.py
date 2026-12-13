from anthill.case.records import CaseRecord, TaskContract
from anthill.evidence.observation_records import ObservationRecord, OutputStream, RawOutputRef
from anthill.network.raw_outputs import RawOutputError
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.network.errors import UnsupportedCapability
from anthill.network.reads import READ_CLI, ReadRequest


class ReadPermissionPolicy:
    r"""只读查询的设备与操作授权策略。

    **形式化定义**

    设：

    - $K=(u,S_0,R,D_{\mathrm{read}},E)$ 为冻结的 `TaskContract`；
    - $O_{\mathrm{sup}}$ 为当前 Gateway 注册的只读能力集合；
    - $O_{\mathrm{deny}}$ 为 Host 显式禁止的操作集合；
    - $q=(\mathrm{rid},\mathrm{cid},d,o,\sigma,a)$ 为 `ReadRequest`。

    本策略实现判定

    \[
    \operatorname{Check}(K,q)\in
    \{\mathrm{ALLOW},\mathrm{DENY}_{\mathrm{device}},
    \mathrm{DENY}_{\mathrm{operation}}\},
    \]

    其中：

    \[
    \operatorname{Check}(K,q)=\mathrm{ALLOW}
    \iff
    d\notin D_{\mathrm{read}}
    \ \land\
    d\in R
    \ \land\
    o\notin O_{\mathrm{deny}}
    \ \land\
    o\in O_{\mathrm{sup}}.
    \]

    判定失败时抛出领域异常，而不是返回一个可被误读为网络事实的布尔值：

    - $d\in D_{\mathrm{read}}$ 或 $d\notin R$：`PermissionDenied`；
    - $o\in O_{\mathrm{deny}}$：`PermissionDenied`；
    - $o\notin O_{\mathrm{sup}}$：`UnsupportedCapability`。

    **为什么先检查显式拒绝**

    `TaskContract` 强制 $R\cap D_{\mathrm{read}}=\varnothing$。因此，若先检查
    “设备不在可读集合”，被显式拒绝的设备会先命中“不可读”分支，
    使“显式拒绝”分支不可达，也会掩盖真实的拒绝原因。本类先检查
    $D_{\mathrm{read}}$，再检查 $R$，以保证错误语义准确。

    **不变量与语义**

    1. **策略是无状态的**：`check` 不修改 `TaskContract`、`ReadRequest`
       或策略自身；同一输入重复检查得到相同结果。

    2. **能力集合是构造时快照**：构造后对传入集合的修改不会影响策略。

    3. **设备授权与故障排除分离**：

        \[
        d\in E
        \;\not\Rightarrow\;
        d\notin R.
        \]

        `excluded_fault_targets` 只限制“能否把设备作为故障定位目标”，
        不等于禁止读取。本类不检查该集合。

    4. **操作拒绝不等于能力缺失**：显式拒绝是策略决定，未注册是能力问题；
        两者使用不同异常，便于 Host 反馈不同阻塞原因。

    5. **请求合法不是执行成功**：本类只做授权判定，不执行查询，也不判断
        Coverage、执行状态或参数语义是否正确。

    **特别不能混同的事**

    - `readable_devices` 不是“所有设备可读”，也不是工具能力集合。
    - `denied_read_devices` 不是 `excluded_fault_targets`。
    - `supported_operations` 限定已安装的只读操作。
    - 授权通过不表示查询结果完整，也不表示任何 Claim 为 `TRUE`。
    - 授权失败不能伪装成“对象不存在”或“没有路由”。

    **当前实现边界**

    本类只检查设备白名单、设备显式拒绝、操作显式拒绝与操作白名单。
    以下内容必须由 Host、Capability Registry 与 Gateway 保证：

    - `case_id` 是否指向真实存在的 Case；
    - `request.device` 是否位于当前动态调查范围 $\rho_t$，以及
      `request.device` 与 `TaskContract` 是否属于同一 Case；
    - `ReadScope` 是否在任务允许的调查范围内；
    - `args` 是否符合 Operation Schema；
    - 操作是否真的只读、是否需要额外审批；
    - 预算是否足够、请求是否重复、缓存是否仍然适用；
    - 设备平台、适配器与操作能力是否兼容。

    Attributes:
        supported_operations: 当前策略允许的只读能力集合 $O_{\mathrm{sup}}$；
            构造时复制为不可变快照。
        denied_operations: Host 显式禁止的操作集合 $O_{\mathrm{deny}}$；
            默认空集，显式拒绝优先于能力白名单。
    """

    def __init__(
        self,
        supported_operations: set[str],
        denied_operations: set[str] | None = None,
        allowed_config_sections: set[str] | None = None,
        denied_config_sections: set[str] | None = None,
    ) -> None:
        """初始化只读授权策略。

        Args:
            supported_operations: Gateway 当前注册且允许调用的只读能力标识。
            denied_operations: Host 显式禁止的操作标识；默认空集。
                显式拒绝优先于 `supported_operations`。
            allowed_config_sections: 显式允许的配置切片；默认为空。
            denied_config_sections: 显式禁止的配置切片；默认空集。
        """
        self._supported = frozenset(supported_operations)
        self._denied = frozenset(denied_operations or ())
        self._allowed_sections = frozenset(allowed_config_sections or ())
        self._denied_sections = frozenset(denied_config_sections or ())

    @classmethod
    def for_task(cls, task: TaskContract, *, operations: frozenset[str] | None = None) -> "ReadPermissionPolicy":
        return cls(
            set(task.allowed_operations if operations is None else operations), set(task.denied_operations),
            set(task.allowed_config_sections), set(task.denied_config_sections),
        )

    @property
    def supported_operations(self) -> frozenset[str]:
        r"""返回构造时冻结的只读能力集合 $O_{\mathrm{sup}}$。"""
        return self._supported

    @property
    def denied_operations(self) -> frozenset[str]:
        r"""返回构造时冻结的显式拒绝操作集合 $O_{\mathrm{deny}}$。"""
        return self._denied

    @property
    def allowed_config_sections(self) -> frozenset[str]:
        r"""返回允许读取的配置切片集合。"""
        return self._allowed_sections

    @property
    def denied_config_sections(self) -> frozenset[str]:
        r"""返回显式拒绝的配置切片集合。"""
        return self._denied_sections

    def check(self, task: TaskContract, request: ReadRequest) -> None:
        """检查一次读取请求是否满足设备与操作授权。

        检查顺序为：

        1. 设备是否被 `TaskContract` 显式拒绝；
        2. 设备是否在可读集合中；
        3. 操作是否被显式拒绝；
        4. 操作是否在已注册能力集合中；
        5. 对 READ_DEVICE_CONFIG，检查切片范围是否同时满足 Task 与 Policy 授权。

        Args:
            task: 当前 Case 的冻结任务契约。
            request: 待检查的只读查询请求。

        Returns:
            `None` 表示授权通过。

        Raises:
            PermissionDenied: 设备被显式拒绝、设备不可读、操作被显式拒绝，
                或配置切片超出授权范围。
            UnsupportedCapability: 操作未在 `supported_operations` 中注册。
        """
        # TaskContract 保证 readable 与 denied 不相交，因此必须先检查显式拒绝，
        # 否则被拒绝的设备会先命中“不可读”分支，真实原因不可达。
        if request.device in task.denied_read_devices:
            raise PermissionDenied(f"device read denied: {request.device}")
        if request.device not in task.readable_devices:
            raise PermissionDenied(f"device not readable: {request.device}")
        if request.operation in self._denied or request.operation in task.denied_operations:
            raise PermissionDenied(f"operation denied: {request.operation}")
        if request.operation not in self._supported:
            raise UnsupportedCapability(request.operation)

        section = None
        structured_config = request.operation == "READ_DEVICE_CONFIG"
        if structured_config:
            section = request.args.get("section")
        elif request.operation == READ_CLI and isinstance(
            command := request.args.get("command"), str,
        ):
            tokens = command.split()
            if len(tokens) == 3 and tokens[:2] == ["show", "running-config"]:
                section = tokens[2].removesuffix("d")
        if section is None:
            return
        if not isinstance(section, str):
            raise ContractViolation("config section must be a string")
        if section in task.denied_config_sections:
            raise PermissionDenied(f"config section denied by task: {section}")
        if section not in task.allowed_config_sections:
            raise PermissionDenied(f"config section not allowed by task: {section}")
        if section in self._denied_sections:
            raise PermissionDenied(f"config section denied by policy: {section}")
        if section not in self._allowed_sections:
            raise PermissionDenied(f"config section not allowed by policy: {section}")


def authorize_raw_stream(
    case: CaseRecord, current: CaseRecord, observation: ObservationRecord | None,
    stream: OutputStream,
) -> tuple[ObservationRecord, RawOutputRef]:
    """Bind the committed observation to the current task before disclosing a raw stream."""
    if case.case_id != current.case_id or current.task != case.task:
        raise RawOutputError("RAW_OUTPUT_CASE_CONTEXT_MISMATCH")
    if observation is None:
        raise RawOutputError("RAW_OUTPUT_OBSERVATION_NOT_COMMITTED")
    if (
        observation.raw_archive_status != "AVAILABLE" or observation.request is None
        or not observation.matches_request(observation.request)
    ):
        raise RawOutputError("RAW_OUTPUT_UNAVAILABLE")
    ReadPermissionPolicy.for_task(current.task).check(current.task, observation.request)
    ref = next((item for item in observation.raw_output_refs if item.stream == stream), None)
    if ref is None:
        raise RawOutputError("RAW_OUTPUT_STREAM_UNAVAILABLE")
    return observation, ref
