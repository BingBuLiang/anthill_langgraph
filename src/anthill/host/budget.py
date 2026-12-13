from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from math import inf
from uuid import uuid4

from pydantic import JsonValue

from anthill.host.resources import BudgetResource
from anthill.host.exceptions import BudgetExceeded
from anthill.contracts.errors import ContractViolation


def wire_balance(value: int | float | None) -> int | None:
    """Represent uncapped availability without emitting non-JSON Infinity."""
    return None if value is None or value == inf else int(value)


def reservation_key(case_id: str, request_id: str) -> str:
    """Identify a network-read reservation by its Case and request."""
    return f"network-read:{case_id}:{request_id}"


def protected_resources(budget: "BudgetLedger", purpose: str) -> dict[BudgetResource, int]:
    prefix = f"case-protection:{purpose}:"
    return next(({r: n for r, n in amounts.items() if n is not None} for key, amounts in budget.reservations.items()
                 if key.startswith(prefix)), {})


def set_protected_resources(
    budget: "BudgetLedger", purpose: str, amounts: dict[BudgetResource, int],
) -> None:
    """Replace a Case protection in the caller's serialized budget transaction."""
    prefix = f"case-protection:{purpose}:"
    current = protected_resources(budget, purpose)
    if current == amounts:
        return
    budget._validate_amounts("protection", amounts, positive=True)
    for resource, amount in amounts.items():
        if amount > budget.available(resource) + current.get(resource, 0):
            raise BudgetExceeded(f"{resource.value} exhausted")
    for key in tuple(budget.reservations):
        if key.startswith(prefix):
            budget.release(key)
    if amounts:
        budget.reserve(prefix + uuid4().hex, amounts)


@dataclass
class BudgetLedger:
    r"""按资源维度记录限额、预留与实际消耗的预算账本。

    **形式化定义**

    设：

    - $\mathcal R$ 为 `BudgetResource` 资源维度集合；
    - $\mathcal K\subseteq\Sigma^{+}$ 为预留键（幂等键）空间；
    - $\mathbb N_0=\{0,1,2,\dots\}$ 为非负整数集合；
    - $L:\mathcal R\to\mathbb N_0$ 为各资源限额；
    - $U:\mathcal R\to\mathbb N_0$ 为已提交的实际消耗；
    - $P:\mathcal K\rightharpoonup(\mathcal R\to\mathbb N_0)$
      为当前待提交的预留；
    - $C:\mathcal K\rightharpoonup(\mathcal R\to\mathbb N_0)$
      为已完成提交的实际消耗；
    - $P_0:\mathcal K\rightharpoonup(\mathcal R\to\mathbb N_0)$
      为预留时的原始请求，用于幂等校验；
    - $S\subseteq\mathcal K$ 为已释放的预留键集合。

    账本状态可写成

    \[
    B=(L,U,P,C,P_0,S).
    \]

    对资源 $r\in\mathcal R$，可用额度为

    \[
    A(r)
    =L(r)-U(r)-\sum_{k\in\operatorname{dom}(P)}P(k)(r).
    \]

    该式中的三项分别表示“总限额”“已实际消耗”和“已预留但尚未提交”。
    只有 $A(r)\ge 0$ 时，新的预留才可能成功。

    **预留生命周期**

    1. `reserve(k,p)`：若 $k\notin\operatorname{dom}(P_0)$，在 $p(r)\le A(r)$
       时令 $P(k)=P_0(k)=p$；若 $k$ 已存在、$p=P_0(k)$ 且仍待提交，
       则幂等返回，不重复占用额度。
    2. `commit(k,a)`：若 $k\in\operatorname{dom}(C)$ 且 $a=C(k)$，幂等返回；
       否则要求 $P(k)$ 存在且 $a(r)\le P(k)(r)$；随后
       $U(r)\leftarrow U(r)+a(r)$，移除 $P(k)$，并令 $C(k)=a$。
    3. `release(k)`：若 $k\in S$，幂等返回；否则要求 $k$ 尚未提交，
       移除 $P(k)$ 并令 $k\in S$，释放其占用的额度。

    预留不等于消耗：`reserve` 只占用额度，`commit` 才把实际使用计入 $U$。
    已提交的额度不能通过 `release` 退回。

    **不变量**

    1. **非负性**：

        \[
        L(r),U(r),P(k)(r),C(k)(r),P_0(k)(r)\in\mathbb N_0.
        \]

    2. **容量约束**：

        \[
        U(r)+\sum_{k\in\operatorname{dom}(P)}P(k)(r)\le L(r).
        \]

    3. **预留与完成互斥**：

        \[
        \operatorname{dom}(P)\cap\operatorname{dom}(C)=\varnothing.
        \]

    4. **完成不超过预留**：

        \[
        k\in\operatorname{dom}(C)
        \ \Rightarrow\
        \forall r:\ C(k)(r)\le P_0(k)(r).
        \]

    5. **释放键不可复用**：

        \[
        k\in S
        \ \Rightarrow\
        k\notin\operatorname{dom}(P)\ \land\
        k\notin\operatorname{dom}(C).
        \]

    6. **幂等性**：对仍处于待提交状态的预留，相同键与相同请求重复
       `reserve` 不改变状态；相同键与相同实际值重复 `commit` 不重复
       计入 $U$；已释放键再次 `release` 不改变状态。

    7. **资源维度独立**：不同 `BudgetResource` 不能加总成一个综合整数；
       每个维度分别检查与消耗。

    **特别不能混同的事**

    - 预算耗尽不是诊断结论，也不表示任何 Hypothesis 为 `FALSE`。
    - 预留不是实际消耗；`available` 扣除预留，但 `used` 不因预留增加。
    - 释放预留不是退款；已经 `commit` 的消耗不能撤销。
    - `limits` 中缺失的合法资源不是“无限额度”，而是零额度，预留会因
      额度不足而失败；不是 `BudgetResource` 的资源键才是非法契约输入。
    - 本账本不是并发安全的共享对象；Host 必须串行化对同一账本的写入，
      或在外层加锁。它也不负责持久化、跨进程同步与时间预算。

    **当前实现边界**

    本类只维护内存中的预算数值与幂等键，不负责：

    - 预算策略的来源与审批；
    - 操作实际消耗的测量；
    - 超时、Token 计数等资源的外部采集；
    - 并发控制、事务、持久化与崩溃恢复；
    - Case 级预算与子任务预算的层级分配。

    六个公开字段是为了保持账本可检查与可序列化，但直接赋值或原地修改
    字典会绕过 `__post_init__` 与方法中的不变量；调用方必须通过
    `reserve`、`commit`、`release` 改变状态。

    委派任务不得通过构造新的账本悄悄扩大 Case 总预算；这属于 Host 的策略责任。

    Attributes:
        limits: 各资源的总限额 $L$；未出现的资源按零额度处理，显式 None 表示计量但不设上限。
        used: 已提交的实际消耗 $U$。
        reservations: 当前待提交的预留 $P$，键为幂等键。
        completed: 已提交的实际消耗记录 $C$，用于重复提交幂等校验。
        planned: 预留时的原始请求 $P_0$，用于重复预留的载荷校验。
        released: 已释放的预留键集合 $S$；已释放键不能再次使用。
    """

    limits: dict[BudgetResource, int | None]
    used: dict[BudgetResource, int] = field(default_factory=dict)
    reservations: dict[str, dict[BudgetResource, int | None]] = field(default_factory=dict)
    completed: dict[str, dict[BudgetResource, int]] = field(default_factory=dict)
    planned: dict[str, dict[BudgetResource, int | None]] = field(default_factory=dict)
    released: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        """复制输入容器并校验账本初始状态。

        复制避免调用方在构造后原地修改嵌套字典，绕过账本不变量。
        校验失败抛出 `ContractViolation`，而不是静默修正状态。

        Raises:
            ContractViolation: 初始状态违反非负性、容量、预留/完成互斥、
                释放键约束或完成不超过预留等不变量。
        """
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
                if label == "completed":
                    self._validate_amounts(f"{label}[{key}]", amounts, positive=False)
                else:
                    self._validate_amounts(f"{label}[{key}]", {
                        r: 0 if v is None else v for r, v in amounts.items()
                    }, positive=False)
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
                if (limit := self.planned[key][resource]) is not None and amount > limit:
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
                if resource not in self.limits or (ceiling is not None and (amount is None or amount > ceiling)):
                    raise ContractViolation(
                        f"planned budget exceeds limit for {key}/{resource.value}"
                    )
        reserved_resources = {
            resource for payload in self.reservations.values() for resource in payload
        }
        for resource in reserved_resources:
            reserved = sum(payload.get(resource, 0) or 0 for payload in self.reservations.values())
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
        """校验一组资源金额的键与取值。

        Args:
            label: 用于错误消息的字段路径。
            amounts: 待校验的资源金额映射。
            positive: 为 `True` 时要求每个金额严格大于零；
                为 `False` 时只要求非负。

        Raises:
            ContractViolation: 出现非法资源键、非整数金额、负金额或非正金额。
        """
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
        r"""返回某资源当前可预留的额度。

        \[
        A(r)=L(r)-U(r)-\sum_{k\in\operatorname{dom}(P)}P(k)(r).
        \]

        Args:
            resource: 要查询的资源维度。

        Returns:
            当前可用额度；未在 `limits` 中声明的资源返回 `0`。
            在账本不变量成立时，返回值非负。

        Notes:
            本方法只读，不修改账本。
        """
        remaining = self.remaining(resource)
        return inf if remaining is None else remaining

    def remaining(self, resource: BudgetResource) -> int | None:
        """Native nullable balance; None is allocated, metered and uncapped."""
        ceiling = self.limits.get(resource, 0)
        if ceiling is None:
            return None
        reserved = sum(payload.get(resource, 0) or 0 for payload in self.reservations.values())
        return ceiling - self.used.get(resource, 0) - reserved

    def reserve_lease(self, key: str, request: dict[BudgetResource, int | None]) -> None:
        """Reserve a child grant, including explicit zero or uncapped dimensions."""
        if not request:
            raise ContractViolation("lease request must not be empty")
        self._validate_amounts("lease", {
            r: 0 if n is None else n for r, n in request.items()
        }, positive=False)
        self._reserve(key, request)

    def _reserve(self, key: str, request: dict[BudgetResource, int | None]) -> None:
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
            if resource not in self.limits or (remaining is not None and (amount is None or amount > remaining)):
                raise BudgetExceeded(f"{resource.value} exhausted")
        self.reservations[key] = dict(request)
        self.planned[key] = dict(request)

    def reserve(self, key: str, request: dict[BudgetResource, int]) -> None:
        """为一次操作预留预算。

        预留只占用可用额度，不增加 `used`。在同一预留仍待提交时，相同
        `key` 与相同 `request` 重复调用是幂等的；相同 `key` 携带不同载荷
        则违反契约。

        Args:
            key: 预留幂等键；必须非空，且在释放或完成前不能改变载荷。
            request: 资源到预留金额的映射；必须非空，金额必须为正，
                资源必须是 `BudgetResource`。未在 `limits` 中声明的资源
                按零额度处理。

        Raises:
            ContractViolation: 键为空、请求为空、金额非正或非整数、资源键
                非法、键已提交、键已释放，或相同键使用了不同载荷。
            BudgetExceeded: 任一资源可用额度不足，包括未在 `limits` 中
                声明而按零额度处理的资源。
        """
        if not request:
            raise ContractViolation("reservation request must not be empty")
        self._validate_amounts("reservation", request, positive=True)
        self._reserve(key, request)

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
        """提交一次预留的实际消耗。

        实际消耗必须针对已预留的资源，且不能超过预留上限。未使用的预留
        额度在提交时自动释放；实际消耗一旦提交，不能再通过 `release` 退回。
        相同 `key` 与相同 `actual` 重复调用是幂等的。

        Args:
            key: 待提交的预留键；必须非空。
            actual: 资源到实际消耗量的映射；金额必须非负且为整数，
                且只能包含该预留已经声明的资源。

        Raises:
            ContractViolation: 键为空、键已释放、预留不存在、实际值含未预留
                资源、实际值超过预留，或重复提交使用了不同实际值。
        """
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
            if (limit := planned[resource]) is not None and amount > limit:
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
        """释放一个尚未提交的预留。

        释放后额度重新可用，且该键进入 `released`，不能再被用于新的预留。
        已完成提交的预留不能释放；对已释放键重复调用是幂等的。

        Args:
            key: 待释放的预留键；必须非空。

        Raises:
            ContractViolation: 键为空、预留已完成提交、键从未规划，或键
                处于非待提交状态且不是已释放状态。
        """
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


ACCESS_RESOURCES = (BudgetResource.EVIDENCE_ACCESS, BudgetResource.ARCHIVE_SCAN_BYTES, BudgetResource.MODEL_RAW_BYTES)
ACCESS_LIMITS = {
    BudgetResource.EVIDENCE_ACCESS: None,
    BudgetResource.ARCHIVE_SCAN_BYTES: 64 * 1024 * 1024,
    # Count fresh delivery per principal. A Case-wide cap is opt-in: the same
    # capture may need independent delivery to Scoping, GDA and several HVAs.
    BudgetResource.MODEL_RAW_BYTES: None,
}


# Preserve the existing first-delivery reservation independently of the send cap.
VERIFICATION_RAW_PROTECTION = 24 * 1024


DEFAULT_QUOTAS: Mapping[BudgetResource, int | None] = {
    BudgetResource.NETWORK_READ: None,
}
DEFAULT_VERIFICATION_PROTECTION = {
    BudgetResource.LLM_CALL: 2,
    BudgetResource.MODEL_RAW_BYTES: VERIFICATION_RAW_PROTECTION,
}
DEFAULT_SETTLEMENT_PROTECTION = {BudgetResource.LLM_CALL: 1}


def diagnosis_budget(
    quotas: Mapping[BudgetResource, int | None], *, model_calls: int, persistent: bool, scoping_research: bool,
) -> BudgetLedger:
    return BudgetLedger({
        **(ACCESS_LIMITS if persistent else {}),
        BudgetResource.LLM_CALL: model_calls,
        **quotas,
        BudgetResource.SCOPE_PIVOT: 2,
        **({resource: None for resource in (
            BudgetResource.LLM_CALL, BudgetResource.NETWORK_READ, *ACCESS_RESOURCES,
        )} if scoping_research else {}),
    })


def protect_collaboration(
    budget: BudgetLedger, *, verification: Mapping[BudgetResource, int], settlement: Mapping[BudgetResource, int],
) -> dict[str, JsonValue]:
    """Protect both purposes together and leave one model call available for diagnosis."""
    available = all(
        resource not in budget.limits
        or verification.get(resource, 0) + settlement.get(resource, 0)
        + int(resource == BudgetResource.LLM_CALL) <= budget.available(resource)
        for resource in verification.keys() | settlement.keys()
    )
    if available:
        for purpose, limits in (("verification", verification), ("settlement", settlement)):
            set_protected_resources(budget, purpose, {
                resource: amount for resource, amount in limits.items()
                if resource in budget.limits and amount
            })
    return {
        "status": "PROTECTED" if available else "LIMITED",
        "verification": {key.value: amount for key, amount in verification.items()},
        "settlement": {key.value: amount for key, amount in settlement.items()},
    }


def release_collaboration(budget: BudgetLedger) -> None:
    for purpose in ("verification", "settlement"):
        set_protected_resources(budget, purpose, {})


def reserve(
    tx, case_id: str, turn: str, token_bound: int | None, reserve_calls: int = 0,
) -> None:
    """Claim the entire authorized per-call ceiling before leaving the write transaction."""
    if type(token_bound) is not int or token_bound <= 0:
        raise BudgetExceeded("COST_BOUND_UNAVAILABLE")
    revision, ledger = tx.budget(case_id, "execution")
    if ledger.available(BudgetResource.LLM_CALL) <= reserve_calls:
        raise BudgetExceeded("BUDGET_EXHAUSTED")
    ledger.reserve(turn, {BudgetResource.LLM_CALL: 1, BudgetResource.LLM_TOKEN: token_bound})
    tx.replace_budget(case_id, "execution", ledger, expected_revision=revision)


def settle(tx, case_id: str, turn: str, tokens: int | None, *, dispatched: bool = True) -> None:
    """Release only proven pre-dispatch rejections; uncertain charges stay reserved."""
    revision, ledger = tx.budget(case_id, "execution")
    if not dispatched:
        ledger.release(turn)
        tx.record(case_id, kind="not_dispatched", turn=turn)
    elif tokens is None:
        tx.record(case_id, kind="usage_uncertain", turn=turn)
        return
    else:
        ledger.commit(turn, {BudgetResource.LLM_CALL: 1, BudgetResource.LLM_TOKEN: tokens})
    tx.replace_budget(case_id, "execution", ledger, expected_revision=revision)
