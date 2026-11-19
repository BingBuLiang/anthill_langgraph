
class DomainError(Exception):
    """Known, safe-to-report domain failure."""


class ContractViolation(DomainError):
    pass


class PermissionDenied(DomainError):
    pass


class BudgetExceeded(DomainError):
    pass


class UnsupportedCapability(DomainError):
    pass