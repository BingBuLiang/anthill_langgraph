from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from math import inf
from uuid import uuid4

from anthill.contracts.errors import ContractViolation
from anthill.host.exceptions import BudgetExceeded

CASE_MODEL_CALL_LIMIT = 36
CASE_MODEL_SECONDS = 480


class BudgetResource(StrEnum):
    """资源预算维度。"""

    EVIDENCE_ACCESS = "EVIDENCE_ACCESS"
    ARCHIVE_SCAN_BYTES = "ARCHIVE_SCAN_BYTES"
    MODEL_RAW_BYTES = "MODEL_RAW_BYTES"
    """成功恢复的新增原文字节，按实例、观测、流、摘要和区间去重。"""

    NETWORK_READ = "NETWORK_READ"
    """对网络设备的采集或读取操作次数（网络 I/O 成本）。"""

    LLM_CALL = "LLM_CALL"
    """Case 全部模型调用的硬上限，包含交接与纠正。"""

    LLM_REGULAR_CALL = "LLM_REGULAR_CALL"
    """常规模型轮次，不含首次 Scoping 的纯交接与交接纠正。"""

    LLM_TOKEN = "LLM_TOKEN"
    """语言模型调用的 Token 消耗量。"""


def wire_balance(value: int | float | None) -> int | None:
    """Represent uncapped availability without emitting non-JSON Infinity."""
    return None if value is None or value == inf else int(value)


def reservation_key(case_id: str, request_id: str) -> str:
    """Identify a network-read reservation by its Case and request."""
    return f"network-read:{case_id}:{request_id}"


@dataclass
class BudgetLedger:
    """按资源维度记录限额、预留与实际消耗的预算账本。"""

    limits: dict[BudgetResource, int | None]
    used: dict[BudgetResource, int] = field(default_factory=dict)
    reservations: dict[str, dict[BudgetResource, int]] = field(default_factory=dict)
    completed: dict[str, dict[BudgetResource, int]] = field(default_factory=dict)
    planned: dict[str, dict[BudgetResource, int]] = field(default_factory=dict)
    released: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        """复制输入容器并校验账本初始状态。"""
        self.limits = dict(self.limits)
        self.used = dict(self.used)
        self.reservations = {key: dict(value) for key, value in self.reservations.items()}
        self.completed = {key: dict(value) for key, value in self.completed.items()}
        self.planned = {key: dict(value) for key, value in self.planned.items()}
        self.released = set(self.released)

        self._validate_amounts(
            "limits", {key: 0 if amount is None else amount for key, amount in self.limits.items()},
            positive=False,
        )
        self._validate_amounts("used", self.used, positive=False)
        for label, payloads in (
            ("reservations", self.reservations),
            ("completed", self.completed),
            ("planned", self.planned),
        ):
            for key, amounts in payloads.items():
                if not isinstance(key, str) or not key:
                    raise ContractViolation(f"{label} contains an invalid key: {key!r}")
                self._validate_amounts(f"{label}[{key}]", amounts, positive=label != "completed")
                if label != "completed" and not amounts:
                    raise ContractViolation(f"{label}[{key}] must not be empty")

        if not self.reservations.keys() <= self.planned.keys():
            raise ContractViolation("reservation is missing from planned")
        for key, reserved in self.reservations.items():
            if self.planned[key] != reserved:
                raise ContractViolation(f"reservation payload mismatch for {key}")

        if not self.completed.keys() <= self.planned.keys():
            raise ContractViolation("completed reservation is missing from planned")
        for key, actual in self.completed.items():
            for resource, amount in actual.items():
                if resource not in self.planned[key]:
                    raise ContractViolation(
                        f"completed usage contains unplanned resource for {key}"
                    )
                if amount > self.planned[key][resource]:
                    raise ContractViolation(f"completed usage exceeds planned for {key}")

        if self.reservations.keys() & self.completed.keys():
            raise ContractViolation("reservation cannot be pending and completed")
        if not self.released <= self.planned.keys():
            raise ContractViolation("released key is missing from planned")
        if self.released & self.completed.keys():
            raise ContractViolation("completed key cannot be released")
        if self.released & self.reservations.keys():
            raise ContractViolation("pending reservation cannot be released")
        if self.planned.keys() != (
            self.reservations.keys() | self.completed.keys() | self.released
        ):
            raise ContractViolation("planned key is not pending, completed, or released")

        for resource in self.limits.keys() | self.used.keys():
            limit = self.limits.get(resource, 0)
            if limit is not None and self.used.get(resource, 0) > limit:
                raise ContractViolation(f"used budget exceeds limit for {resource.value}")
        for key, amounts in self.planned.items():
            for resource, amount in amounts.items():
                ceiling = self.limits.get(resource, 0)
                if resource not in self.limits or (ceiling is not None and amount > ceiling):
                    raise ContractViolation(
                        f"planned budget exceeds limit for {key}/{resource.value}"
                    )
        reserved_resources = {
            resource for payload in self.reservations.values() for resource in payload
        }
        for resource in reserved_resources:
            reserved = sum(payload.get(resource, 0) for payload in self.reservations.values())
            limit = self.limits.get(resource, 0)
            if limit is not None and self.used.get(resource, 0) + reserved > limit:
                raise ContractViolation(f"reserved budget exceeds limit for {resource.value}")

    @staticmethod
    def _validate_amounts(
        label: str,
        amounts: dict[BudgetResource, int],
        *,
        positive: bool,
    ) -> None:
        """校验一组资源金额的键与取值。"""
        for resource, amount in amounts.items():
            if not isinstance(resource, BudgetResource):
                raise ContractViolation(f"{label} contains an invalid resource: {resource!r}")
            if isinstance(amount, bool) or not isinstance(amount, int):
                raise ContractViolation(
                    f"{label} contains a non-integer amount for {resource.value}"
                )
            if positive and amount <= 0:
                raise ContractViolation(
                    f"{label} contains a non-positive amount for {resource.value}"
                )
            if not positive and amount < 0:
                raise ContractViolation(f"{label} contains a negative amount for {resource.value}")

    def available(self, resource: BudgetResource) -> int | float:
        """返回某资源当前可预留的额度。"""
        remaining = self.remaining(resource)
        return inf if remaining is None else remaining

    def remaining(self, resource: BudgetResource) -> int | None:
        """Native nullable balance; None is allocated, metered and uncapped."""
        ceiling = self.limits.get(resource, 0)
        if ceiling is None:
            return None
        reserved = sum(payload.get(resource, 0) for payload in self.reservations.values())
        return ceiling - self.used.get(resource, 0) - reserved

    def reserve(self, key: str, request: dict[BudgetResource, int]) -> None:
        """为一次操作预留预算。"""
        if not request:
            raise ContractViolation("reservation request must not be empty")
        self._validate_amounts("reservation", request, positive=True)
        if not isinstance(key, str) or not key:
            raise ContractViolation("reservation key must be non-empty")
        if key in self.completed:
            raise ContractViolation("reservation already committed")
        if key in self.released:
            raise ContractViolation("released reservation key cannot be reused")
        if key in self.planned:
            if self.planned[key] != request:
                raise ContractViolation("idempotency key reused with different payload")
            if key not in self.reservations:
                raise ContractViolation("reservation is not pending")
            return
        for resource, amount in request.items():
            remaining = self.remaining(resource)
            if resource not in self.limits or (remaining is not None and amount > remaining):
                raise BudgetExceeded(f"{resource.value} exhausted")
        self.reservations[key] = dict(request)
        self.planned[key] = dict(request)

    @contextmanager
    def reserve_for_recording(self, key: str, request: dict[BudgetResource, int]) -> Iterator[None]:
        """Before dispatch, undo only the fresh hold if its journal write fails."""
        fresh = key not in self.planned
        self.reserve(key, request)
        try:
            yield
        except BaseException:
            if fresh and key in self.reservations:
                del self.reservations[key]
                del self.planned[key]
            raise

    def commit(self, key: str, actual: dict[BudgetResource, int]) -> None:
        """提交一次预留的实际消耗。"""
        if not isinstance(key, str) or not key:
            raise ContractViolation("reservation key must be non-empty")
        if key in self.completed:
            if self.completed[key] != actual:
                raise ContractViolation("duplicate commit with different actual usage")
            return
        if key in self.released:
            raise ContractViolation("released reservation cannot be committed")

        planned = self.reservations.get(key)
        if planned is None:
            raise ContractViolation("missing reservation")

        self._validate_amounts("actual usage", actual, positive=False)
        for resource, amount in actual.items():
            if resource not in planned:
                raise ContractViolation(
                    f"actual usage contains unplanned resource: {resource.value}"
                )
            if amount > planned[resource]:
                raise ContractViolation("actual usage exceeds reservation")

        updated_used = dict(self.used)
        for resource, amount in actual.items():
            updated_used[resource] = updated_used.get(resource, 0) + amount
        for resource, amount in updated_used.items():
            limit = self.limits.get(resource, 0)
            if limit is not None and amount > limit:
                raise ContractViolation(f"committed usage exceeds limit for {resource.value}")

        self.used = updated_used
        self.reservations.pop(key)
        self.completed[key] = dict(actual)

    def release(self, key: str) -> None:
        """释放一个尚未提交的预留。"""
        if not isinstance(key, str) or not key:
            raise ContractViolation("reservation key must be non-empty")
        if key in self.completed:
            raise ContractViolation("cannot release committed reservation")
        if key in self.released:
            return
        if key not in self.planned:
            raise ContractViolation("unknown reservation key")
        if key not in self.reservations:
            raise ContractViolation("reservation is not pending")

        self.reservations.pop(key)
        self.released.add(key)

    def validate_successor(self, updated: "BudgetLedger") -> None:
        if (
            self.limits != updated.limits
            or any(updated.planned.get(key) != amounts for key, amounts in self.planned.items())
            or any(updated.completed.get(key) != amounts for key, amounts in self.completed.items())
            or not self.released <= updated.released
        ):
            raise ContractViolation("budget limits and existing ledger entries are immutable")
        used = dict(self.used)
        for key in updated.completed.keys() - self.completed.keys():
            for resource, amount in updated.completed[key].items():
                used[resource] = used.get(resource, 0) + amount
        if any(used.get(resource, 0) != updated.used.get(resource, 0) for resource in BudgetResource):
            raise ContractViolation("budget usage must match new settlements")


ACCESS_LIMITS = {
    BudgetResource.EVIDENCE_ACCESS: None,
    BudgetResource.ARCHIVE_SCAN_BYTES: 64 * 1024 * 1024,
    # Count newly restored ranges per instance. SDK input and receipt confirmation
    # are independent of this optional Case-wide cap.
    BudgetResource.MODEL_RAW_BYTES: None,
}

ACCESS_RESOURCES = tuple(ACCESS_LIMITS)


DEFAULT_QUOTAS: Mapping[BudgetResource, int | None] = {
    BudgetResource.NETWORK_READ: None,
}


def diagnosis_budget(
    quotas: Mapping[BudgetResource, int | None], *, model_calls: int,
) -> BudgetLedger:
    return BudgetLedger({**ACCESS_LIMITS, BudgetResource.LLM_CALL: model_calls, **quotas})


def reserve(
    tx, case_id: str, turn: str, token_bound: int | None, *, handoff=False, delivery_cost=None,
) -> dict[BudgetResource, int | None]:
    """Reserve the call and return the shared balance including this call."""
    if type(token_bound) is not int or token_bound <= 0:
        raise BudgetExceeded("COST_BOUND_UNAVAILABLE")
    revision, ledger = tx.budget(case_id)
    request = {BudgetResource.LLM_CALL: 1, BudgetResource.LLM_TOKEN: token_bound, **(delivery_cost or {})}
    if not handoff and BudgetResource.LLM_REGULAR_CALL in ledger.limits:
        request[BudgetResource.LLM_REGULAR_CALL] = 1
    remaining = {resource: ledger.remaining(resource) for resource in sorted(ledger.limits)}
    ledger.reserve(turn, request)
    tx.replace_budget(case_id, ledger, expected_revision=revision)
    return remaining


def settle(
    tx, case_id: str, turn: str, tokens: int | None, *, dispatched: bool = True, handoff=False, delivery_cost=None,
) -> None:
    """Release only proven pre-dispatch rejections; uncertain charges stay reserved."""
    revision, ledger = tx.budget(case_id)
    if not dispatched:
        ledger.release(turn)
        tx.record(case_id, kind="not_dispatched", turn=turn)
    elif tokens is None:
        tx.record(case_id, kind="usage_uncertain", turn=turn)
        return
    else:
        actual = {BudgetResource.LLM_CALL: 1, BudgetResource.LLM_TOKEN: tokens, **(delivery_cost or {})}
        # A voluntary handoff is recognizable only after a complete model reply.
        if not handoff and BudgetResource.LLM_REGULAR_CALL in ledger.planned[turn]:
            actual[BudgetResource.LLM_REGULAR_CALL] = 1
        ledger.commit(turn, actual)
    tx.replace_budget(case_id, ledger, expected_revision=revision)


def reserve_tool(tx, case_id, quotas, identity, *, settle=False):
    revision, ledger = tx.budget(case_id)
    ledger.reserve(identity, quotas)
    if settle:
        ledger.commit(identity, quotas)
    tx.replace_budget(case_id, ledger, expected_revision=revision)


def charge(tx, case_id, resource):
    reserve_tool(tx, case_id, {resource: 1}, uuid4().hex, settle=True)


def settle_tool(tx, case_id, identity, actual):
    revision, ledger = tx.budget(case_id)
    ledger.commit(identity, actual)
    tx.replace_budget(case_id, ledger, expected_revision=revision)
