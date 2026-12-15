from anthill.case.records import CaseRecord, TaskContract
from anthill.contracts.errors import PermissionDenied
from anthill.evidence.observations import ObservationRecord, OutputStream, RawOutputRef
from anthill.evidence.raw_outputs import RawOutputError
from anthill.network.errors import UnsupportedRead
from anthill.network.reads import READ_CLI, ReadRequest


class ReadPermissionPolicy:
    """Host grants for CLI reads, including restricted daemon configuration."""

    def __init__(
        self,
        supported_operations: set[str],
        denied_operations: set[str] | None = None,
        allowed_config_sections: set[str] | None = None,
        denied_config_sections: set[str] | None = None,
    ) -> None:
        """初始化只读授权策略。

        Args:
            supported_operations: Host 允许的只读操作。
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
    def for_task(cls, task: TaskContract) -> "ReadPermissionPolicy":
        return cls(
            set(task.allowed_operations), set(task.denied_operations),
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

    def check(self, task: TaskContract, request: ReadRequest) -> None:
        if request.device in task.denied_read_devices:
            raise PermissionDenied(f"device read denied: {request.device}")
        if request.device not in task.readable_devices:
            raise PermissionDenied(f"device not readable: {request.device}")
        if READ_CLI in self._denied or READ_CLI in task.denied_operations:
            raise PermissionDenied("CLI read denied")
        if READ_CLI not in self._supported or READ_CLI not in task.allowed_operations:
            raise UnsupportedRead(READ_CLI)
        tokens = request.command.casefold().split()
        if tokens[:2] in (["display", "current-configuration"], ["show", "running-config"]):
            if "all" in task.denied_config_sections or "all" in self._denied_sections:
                raise PermissionDenied("configuration denied")
            if (len(tokens) != 3 or tokens[0] != "show") and (task.denied_config_sections or self._denied_sections):
                raise PermissionDenied("configuration includes restricted sections")
        if len(tokens) != 3 or tokens[:2] != ["show", "running-config"]:
            return
        section = tokens[2].removesuffix("d")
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
        observation.case_id != current.case_id
        or observation.raw_archive_status != "AVAILABLE" or observation.request is None
        or observation.payload.get("executed_command") != observation.request.command
        or not observation.matches_request(observation.request)
    ):
        raise RawOutputError("RAW_OUTPUT_UNAVAILABLE")
    ReadPermissionPolicy.for_task(current.task).check(current.task, observation.request)
    ref = next((item for item in observation.raw_output_refs if item.stream == stream), None)
    if ref is None:
        raise RawOutputError("RAW_OUTPUT_STREAM_UNAVAILABLE")
    return observation, ref
