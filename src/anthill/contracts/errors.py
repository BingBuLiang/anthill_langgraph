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


class ObservationProcessingError(DomainError):
    """A stored observation could not be interpreted as network data."""

    def __init__(self, observation_id: str, reason: str) -> None:
        self.observation_id = observation_id
        self.reason = reason
        super().__init__(f"{observation_id}: {reason}")
