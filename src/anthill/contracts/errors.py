class DomainError(Exception):
    """Known, safe-to-report domain failure."""


class ContractViolation(DomainError):
    pass


class PermissionDenied(DomainError):
    pass


class ToolCallbackTimeout(TimeoutError):
    """The SDK bridge stopped waiting for a tool result. Execution may still complete."""
