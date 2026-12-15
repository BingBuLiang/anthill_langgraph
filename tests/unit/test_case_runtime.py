from pathlib import Path
from typing import Any

import pytest

from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.host.budget import BudgetLedger, diagnosis_budget, reserve, settle
from anthill.host.exceptions import BudgetExceeded
from anthill.host.policy import ReadPermissionPolicy
from anthill.host.budget import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.errors import UnsupportedRead
from anthill.network.reads import ReadRequest


def make_task(**overrides: Any) -> TaskContract:
    # 这里刻意用 Any 而不是 object：`TaskContract(**values)` 依赖 dict 解包的动态性，
    # 标成 object 会让 pyright 认为每个字段都是 object，从而无法与构造签名匹配。
    values: dict[str, Any] = {
        "question": "why is the route missing?",
        "goal": DiagnosisGoal.single_symptom("route missing"),
        "readable_devices": {"core-1", "core-2"},
    }
    values.update(overrides)
    return TaskContract(**values)


def make_request(device="core-1"):
    return ReadRequest(request_id="req-1", case_id="case-1", device=device, command="show version")


def test_budget_reserve_commit_release() -> None:
    ledger = BudgetLedger(limits={BudgetResource.NETWORK_READ: 5})

    ledger.reserve("read-1", {BudgetResource.NETWORK_READ: 2})
    assert ledger.available(BudgetResource.NETWORK_READ) == 3
    assert ledger.used == {}

    ledger.commit("read-1", {BudgetResource.NETWORK_READ: 1})
    assert ledger.available(BudgetResource.NETWORK_READ) == 4
    assert ledger.used == {BudgetResource.NETWORK_READ: 1}

    ledger.reserve("read-2", {BudgetResource.NETWORK_READ: 3})
    assert ledger.available(BudgetResource.NETWORK_READ) == 1

    ledger.release("read-2")
    assert ledger.available(BudgetResource.NETWORK_READ) == 4
    assert "read-2" in ledger.released


def test_budget_reserve_and_commit_are_idempotent() -> None:
    ledger = BudgetLedger(limits={BudgetResource.LLM_CALL: 2})
    request = {BudgetResource.LLM_CALL: 1}

    ledger.reserve("call-1", request)
    ledger.reserve("call-1", request)
    assert ledger.available(BudgetResource.LLM_CALL) == 1

    ledger.commit("call-1", request)
    ledger.commit("call-1", request)
    assert ledger.used == {BudgetResource.LLM_CALL: 1}


def test_budget_rejects_conflicting_or_invalid_operations() -> None:
    ledger = BudgetLedger(limits={BudgetResource.NETWORK_READ: 2})

    with pytest.raises(ContractViolation):
        ledger.reserve("", {BudgetResource.NETWORK_READ: 1})
    with pytest.raises(ContractViolation):
        ledger.reserve("read-0", {})
    with pytest.raises(ContractViolation):
        ledger.reserve("read-0", {BudgetResource.NETWORK_READ: 0})
    with pytest.raises(ContractViolation):
        ledger.reserve("read-0", {BudgetResource.NETWORK_READ: -1})
    with pytest.raises(BudgetExceeded):
        ledger.reserve("read-0", {BudgetResource.LLM_CALL: 1})
    with pytest.raises(ContractViolation):
        ledger.reserve("read-0", {"NETWORK_READ": 1})  # type: ignore[dict-item]
    with pytest.raises(BudgetExceeded):
        ledger.reserve("read-0", {BudgetResource.NETWORK_READ: 3})

    ledger.reserve("read-1", {BudgetResource.NETWORK_READ: 1})
    with pytest.raises(ContractViolation):
        ledger.reserve("read-1", {BudgetResource.NETWORK_READ: 2})

    ledger.commit("read-1", {BudgetResource.NETWORK_READ: 0})
    with pytest.raises(ContractViolation):
        ledger.reserve("read-1", {BudgetResource.NETWORK_READ: 1})
    with pytest.raises(ContractViolation):
        ledger.commit("read-1", {BudgetResource.NETWORK_READ: 1})
    with pytest.raises(ContractViolation):
        ledger.release("read-1")


def test_budget_commit_cannot_exceed_reservation() -> None:
    ledger = BudgetLedger(limits={BudgetResource.LLM_TOKEN: 10})
    ledger.reserve("token-1", {BudgetResource.LLM_TOKEN: 4})

    with pytest.raises(ContractViolation):
        ledger.commit("token-1", {BudgetResource.LLM_TOKEN: 5})
    with pytest.raises(ContractViolation):
        ledger.commit("token-1", {BudgetResource.NETWORK_READ: 1})
    with pytest.raises(ContractViolation):
        ledger.commit("unknown", {BudgetResource.LLM_TOKEN: 1})


def test_budget_release_is_idempotent_and_unknown_key_is_rejected() -> None:
    ledger = BudgetLedger(limits={BudgetResource.LLM_CALL: 1})
    ledger.reserve("step-1", {BudgetResource.LLM_CALL: 1})
    ledger.release("step-1")
    ledger.release("step-1")

    with pytest.raises(ContractViolation):
        ledger.release("unknown")
    with pytest.raises(ContractViolation):
        ledger.reserve("step-1", {BudgetResource.LLM_CALL: 1})


def test_read_permission_policy_checks_device_and_operation() -> None:
    task = make_task(
        readable_devices=frozenset({"core-1", "core-3"}),
        denied_read_devices=frozenset({"core-2"}),
        excluded_fault_targets=frozenset({"core-1"}), allowed_operations={"READ_CLI"},
    )
    policy = ReadPermissionPolicy(
        supported_operations={"READ_CLI"},
        denied_operations={"READ_RUNNING_CONFIG"},
    )

    policy.check(task, make_request())

    with pytest.raises(PermissionDenied, match="denied"):
        policy.check(task, make_request(device="core-2"))
    with pytest.raises(PermissionDenied, match="not readable"):
        policy.check(task, make_request(device="core-4"))
    with pytest.raises(UnsupportedRead):
        ReadPermissionPolicy(set()).check(task, make_request())


def test_budget_commit_releases_unused_reservation() -> None:
    ledger = BudgetLedger(limits={BudgetResource.NETWORK_READ: 5})
    ledger.reserve("read-1", {BudgetResource.NETWORK_READ: 4})
    assert ledger.available(BudgetResource.NETWORK_READ) == 1

    ledger.commit("read-1", {BudgetResource.NETWORK_READ: 1})
    assert ledger.available(BudgetResource.NETWORK_READ) == 4
    assert ledger.used == {BudgetResource.NETWORK_READ: 1}
    assert "read-1" not in ledger.reservations
    assert ledger.completed == {"read-1": {BudgetResource.NETWORK_READ: 1}}


@pytest.mark.parametrize("amount", [None, 0])
def test_uncapped_limit_does_not_allow_nonpositive_operation_holds(amount: int | None) -> None:
    resource = BudgetResource.NETWORK_READ
    payload: Any = {resource: amount}
    ledger = BudgetLedger({resource: None})

    with pytest.raises(ContractViolation):
        ledger.reserve("invalid", payload)
    with pytest.raises(ContractViolation):
        BudgetLedger(
            {resource: None}, reservations={"invalid": payload}, planned={"invalid": payload},
        )
    with pytest.raises(ContractViolation):
        BudgetLedger({resource: None}, planned={"invalid": payload}, completed={"invalid": {}})
    assert ledger.reservations == {}


def test_model_settlement_preserves_uncertain_hold_but_releases_preflight(tmp_path: Path) -> None:
    store = SQLiteDomainStore(tmp_path / "runtime.sqlite3")
    case = "case:settlement"
    calls = BudgetResource.LLM_CALL
    tokens = BudgetResource.LLM_TOKEN
    ledger = diagnosis_budget({tokens: 20, BudgetResource.NETWORK_READ: None}, model_calls=3)
    assert ledger.limits[BudgetResource.ARCHIVE_SCAN_BYTES] == 64 * 1024 * 1024
    assert ledger.remaining(BudgetResource.EVIDENCE_ACCESS) is None
    assert ledger.remaining(BudgetResource.MODEL_RAW_BYTES) is None
    with store.transaction() as tx:
        tx.create(CaseRecord(case_id=case, task=make_task()))
        tx.create_budget(case, ledger)
        reserve(tx, case, "uncertain", 10)
        settle(tx, case, "uncertain", None)
        reserve(tx, case, "preflight", 10)
        settle(tx, case, "preflight", None, dispatched=False)
        reserve(tx, case, "success", 10)
        settle(tx, case, "success", 8)

    with store.transaction(write=False) as tx:
        _, actual = tx.budget(case)
        events = tx.diagnosis_events(case)
        assert actual.reservations == {"uncertain": {calls: 1, tokens: 10}}
        assert actual.used == {calls: 1, tokens: 8}
        assert actual.released == {"preflight"}
        assert actual.remaining(calls) == 1
        assert actual.remaining(tokens) == 2
        assert [(event["kind"], event["turn"]) for event in events] == [
            ("usage_uncertain", "uncertain"), ("not_dispatched", "preflight"),
        ]

    with pytest.raises(BudgetExceeded), store.transaction() as tx:
        reserve(tx, case, "would-overspend", 3)


def test_budget_initial_state_is_validated() -> None:
    ledger = BudgetLedger(
        limits={BudgetResource.NETWORK_READ: 2},
        planned={"read-1": {BudgetResource.NETWORK_READ: 1}},
        released={"read-1"},
    )
    assert ledger.released == {"read-1"}

    invalid_states = [
        dict(limits={BudgetResource.NETWORK_READ: -1}),
        dict(
            limits={BudgetResource.NETWORK_READ: 1},
            used={BudgetResource.NETWORK_READ: 2},
        ),
        dict(
            limits={BudgetResource.NETWORK_READ: 2},
            planned={"read-1": {BudgetResource.NETWORK_READ: 1}},
        ),
        dict(
            limits={BudgetResource.NETWORK_READ: 2},
            planned={"read-1": {BudgetResource.NETWORK_READ: 1}},
            reservations={"read-1": {BudgetResource.NETWORK_READ: 2}},
        ),
        dict(
            limits={BudgetResource.NETWORK_READ: 2},
            planned={"read-1": {BudgetResource.NETWORK_READ: 1}},
            completed={"read-1": {BudgetResource.NETWORK_READ: 2}},
        ),
        dict(
            limits={BudgetResource.NETWORK_READ: 2},
            planned={"read-1": {BudgetResource.NETWORK_READ: 1}},
            completed={"read-1": {}},
            released={"read-1"},
        ),
        dict(
            limits={BudgetResource.NETWORK_READ: 1},
            planned={"read-1": {BudgetResource.NETWORK_READ: 2}},
            released={"read-1"},
        ),
        dict(
            limits={BudgetResource.NETWORK_READ: 1},
            planned={"read-1": {BudgetResource.LLM_CALL: 1}},
            released={"read-1"},
        ),
        dict(limits={BudgetResource.NETWORK_READ: True}),
    ]
    for state in invalid_states:
        with pytest.raises(ContractViolation):
            BudgetLedger(**state)  # type: ignore[arg-type]


def test_read_permission_policy_uses_snapshots_and_denies_explicitly() -> None:
    supported = {"READ_CLI"}
    denied = {"READ_CLI"}
    policy = ReadPermissionPolicy(supported, denied)
    supported.clear()
    denied.clear()
    assert policy.supported_operations == policy.denied_operations == {"READ_CLI"}
    with pytest.raises(PermissionDenied):
        policy.check(make_task(readable_devices={"core-1"}, allowed_operations={"READ_CLI"}), make_request())


@pytest.mark.parametrize("field", ["command", "request_id", "case_id", "device"])
def test_read_request_non_empty_identifiers(field):
    values = make_request().model_dump()
    with pytest.raises(ValueError):
        ReadRequest(**(values | {field: ""}))
    with pytest.raises(ValueError):
        ReadRequest(**values, scope={})


def test_unrecorded_hold_rolls_back_only_the_new_pending_read() -> None:
    request = {BudgetResource.NETWORK_READ: 1}
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 3})
    budget.reserve("existing", request)
    for key in ("new", "existing"):
        with pytest.raises(OSError):
            with budget.reserve_for_recording(key, request):
                raise OSError("journal unavailable")
        assert budget.reservations == budget.planned == {"existing": request}
    with budget.reserve_for_recording("new", request):
        assert budget.remaining(BudgetResource.NETWORK_READ) == 1
    assert budget.reservations == {"existing": request, "new": request}
    budget.commit("new", request)
    assert budget.used[BudgetResource.NETWORK_READ] == 1


@pytest.mark.parametrize("command", [
    "display current-configuration",
    "show running-config",
    "SHOW  RUNNING-CONFIG OSPFD",
    "show running-config bgpd extra",
    "show running-config *",
])
def test_config_reads_cannot_bypass_restricted_sections(command):
    task = make_task(allowed_operations={"READ_CLI"}, allowed_config_sections={"bgp"},
                     denied_config_sections={"ospf"})
    policy = ReadPermissionPolicy.for_task(task)
    policy.check(task, make_request().model_copy(update={"command": "show running-config bgpd"}))
    with pytest.raises(PermissionDenied):
        policy.check(task, make_request().model_copy(update={"command": command}))
