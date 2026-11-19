
from dataclasses import dataclass, field
from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import BudgetExceeded, ContractViolation


@dataclass
class BudgetLedger:
    limits: dict[BudgetResource, int]
    used: dict[BudgetResource, int] = field(default_factory=dict)
    reservations: dict[str, dict[BudgetResource, int]] = field(default_factory=dict)
    completed: dict[str, dict[BudgetResource, int]] = field(default_factory=dict)
    planned: dict[str, dict[BudgetResource, int]] = field(default_factory=dict)
    released: set[str] = field(default_factory=set)

    def available(self, resource: BudgetResource) -> int:
        reserved = sum(x.get(resource, 0) for x in self.reservations.values())
        return self.limits.get(resource, 0) - self.used.get(resource, 0) - reserved

    def reserve(self, key: str, request: dict[BudgetResource, int]) -> None:
        if key in self.planned:
            if self.planned[key] != request:
                raise ContractViolation("idempotency key reused with different payload")
            if key in self.released:
                raise ContractViolation("released key cannot be reused")
            return  # idempotent reserve for identical request
        if any(n < 0 for n in request.values()):
            raise ContractViolation("negative reservation")
        for resource, amount in request.items():
            if amount > self.available(resource):
                raise BudgetExceeded(f"{resource.value} exhausted")
        self.reservations[key] = dict(request)
        self.planned[key] = dict(request)

    def commit(self, key: str, actual: dict[BudgetResource, int]) -> None:
        if key in self.completed:
            if self.completed[key] != actual:
                raise ContractViolation("duplicate commit with different actual usage")
            return
        planned = self.reservations.get(key)
        if planned is None:
            raise ContractViolation("missing reservation")
        for resource, amount in actual.items():
            if amount < 0 or amount > planned.get(resource, 0):
                raise ContractViolation("actual exceeds reservation")
        for resource, amount in actual.items():
            self.used[resource] = self.used.get(resource, 0) + amount
        self.reservations.pop(key)
        self.completed[key] = dict(actual)

    def release(self, key: str) -> None:
        if key in self.completed:
            raise ContractViolation("cannot release committed reservation")
        if key in self.reservations:
            self.reservations.pop(key)
            self.released.add(key)