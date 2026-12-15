import re

from anthill.contracts.errors import DomainError, PermissionDenied


def cli_output_status(command: str, text: str) -> str:
    """Classify the response envelope only. Output alone proves no domain fact."""
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    if lines and (
        lines[0] == command
        or re.fullmatch(r"(?:<[^<>]+>|\[[^\]]+\]|\S+[>#])\s*" + re.escape(command), lines[0], re.I)
    ):
        lines.pop(0)
    if not lines:
        return "EMPTY_OUTPUT"
    if lines[0] == "^":
        lines.pop(0)
    if len(lines) == 1 and re.fullmatch(
        r"(?:Error:|%)\s*(?:Incomplete command|Unrecognized command|Wrong parameter|"
        r"Ambiguous command|Invalid input|Unknown command)(?:\s.*|[.:])?",
        lines[0],
        re.I,
    ):
        return "COMMAND_ERROR"
    return "OUTPUT_PRESENT"


class CliCommandDenied(PermissionDenied):
    """CLI 准入拒绝，保留 Host 决定的可执行命令目录。"""

    def __init__(
        self, *, code: str, reason: str, device: str, allowed_commands: tuple[str, ...] = ()
    ) -> None:
        self.code = code
        self.reason = reason
        self.device = device
        self.allowed_commands = allowed_commands
        super().__init__(f"{code}: {reason}")


class UnsupportedRead(DomainError):
    pass
