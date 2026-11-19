from anthill.contracts.case import TaskContract
from anthill.contracts.network import ReadRequest
from anthill.contracts.errors import PermissionDenied, UnsupportedCapability


class ReadPermissionPolicy:
    def __init__(self, supported_operations: set[str]) -> None:
        self._supported = supported_operations

    def check(self, task: TaskContract, request: ReadRequest) -> None:
        if request.device not in task.readable_devices:
            raise PermissionDenied(f"device not readable: {request.device}")
        if request.device in task.denied_read_devices:
            raise PermissionDenied(f"device read denied: {request.device}")
        if request.operation not in self._supported:
            raise UnsupportedCapability(request.operation)
