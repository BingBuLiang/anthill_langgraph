"""The single runtime resource ledger never spends the same capacity twice."""

import pytest

from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import BudgetExceeded
from anthill.host.budget import BudgetLedger


def test_reserved_child_capacity_does_not_make_remaining_case_capacity_available_twice():
    resource = BudgetResource.NETWORK_READ
    ledger = BudgetLedger({resource: 5})
    ledger.reserve("owned-read", {resource: 1})
    ledger.reserve("concurrent-reads", {resource: 4})
    assert ledger.available(resource) == 0
    with pytest.raises(BudgetExceeded):
        ledger.reserve("unauthorized-extra", {resource: 1})
    ledger.commit("owned-read", {resource: 1})
    assert ledger.available(resource) == 0
    ledger.commit("concurrent-reads", {resource: 1})
    assert ledger.used[resource] == 2
    assert ledger.available(resource) == 3
    assert not ledger.reservations
