from anthill.contracts.errors import DomainError, PermissionDenied


class CliCommandDenied(PermissionDenied):
    """CLI 准入拒绝，保留 Host 决定的可执行命令目录。"""

    def __init__(self, *, code: str, reason: str, device: str, allowed_commands: tuple[str, ...] = ()) -> None:
        self.code = code
        self.reason = reason
        self.device = device
        self.allowed_commands = allowed_commands
        super().__init__(f"{code}: {reason}")


class UnsupportedCapability(DomainError):
    pass
