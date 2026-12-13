class DomainError(Exception):
    """Known, safe-to-report domain failure."""


class ContractViolation(DomainError):
    pass


class PermissionDenied(DomainError):
    pass
