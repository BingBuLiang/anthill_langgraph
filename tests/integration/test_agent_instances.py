"""P1 gates against the real store and Host."""

import sqlite3
from dataclasses import replace

import pytest
from test_communication_runtime import CASE, create

from anthill.agents.registry import AgentRoleRegistry
from anthill.contracts.errors import ContractViolation
from anthill.evidence.windows import new_bytes
from anthill.host.history import VERIFIER
from anthill.host.instances import Agent, create_agent
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def test_persistent_instances_and_binding_constraint(tmp_path):
    store = SQLiteDomainStore(tmp_path / "agents.db")
    create(store)
    roles = AgentRoleRegistry.from_package()
    blueprint = roles.get(VERIFIER)
    with store.transaction() as tx:
        tx.add_task(CASE, "T0", ("E1",))
        first, second = [
            create_agent(tx, CASE, blueprint, task_id="T0", hypothesis_id=key)
            for key in ("hyp:a", "hyp:b")
        ]
        assert first.agent_id != second.agent_id
        assert first.blueprint is second.blueprint
        assert first.workspace != second.workspace
        assert (
            "update_claim" in blueprint.tool_tags and "save_diagnosis" not in blueprint.tool_tags
        )
        with pytest.raises(sqlite3.IntegrityError):
            create_agent(tx, CASE, blueprint, task_id="T0", hypothesis_id="hyp:a")
        with pytest.raises(sqlite3.IntegrityError):
            create_agent(tx, CASE, blueprint, task_id="T0", hypothesis_id="hyp:a@2")
        with pytest.raises(sqlite3.IntegrityError):
            create_agent(tx, CASE, blueprint, task_id="missing")
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        assert tx.tasks(CASE) == {"T0": ("E1",)}
        assert [Agent.load(CASE, row, roles) for row in tx.instances(CASE).values()] == [
            first,
            second,
        ]
        changed = AgentRoleRegistry([replace(blueprint, model="changed")])
        with pytest.raises(ContractViolation, match="RECOVERY_ROLE_CHANGED"):
            Agent.load(CASE, tx.instances(CASE)[first.agent_id], changed)


async def test_workspace_history_receipts_and_checkpoint_survive_reopen(tmp_path):
    from anthill.context.capacity import Measurement
    from anthill.context.checkpoint import checkpoint, prepare
    from anthill.context.projection import load_context
    from anthill.host.history import GENERAL, material_delivered
    from anthill.host.results import propose_result
    from tests.archive_fixture import archive_case

    store = SQLiteDomainStore(tmp_path / "workspace.db")
    record, call, context, owner, hooks = archive_case(store)
    case = record(data=b"private-value" * 150 + b"\n").case_id
    roles = AgentRoleRegistry.from_package()
    with store.transaction() as tx:
        before = tx.budget(case)
        sibling = create_agent(tx, case, roles.get(GENERAL), task_id="T0")
        assert tx.budget(case) == before
        assert tx.execution(case)[0] == owner != sibling.agent_id
        with pytest.raises(ContractViolation, match="FINISH_ROOT_REQUIRED"):
            propose_result(tx, case, sibling.agent_id, {"kind": "ABSTAIN", "reason": "No data."})
    await call("record_evidence", observation_id="O1", line_ranges=[[1, 1]])
    await call("query_topology", presented=context())
    initial = context()

    def limit(view):
        tokens = 1200 if "private-value" in str(view) else 500
        return Measurement(tokens, len(str(view)), 1100, 1000, 99999, "test")

    with store.transaction() as tx:
        reduced = prepare(tx, case, owner, initial, hooks["project"], limit)
        assert "E1" not in reduced["projection"]["material_refs"]
        assert reduced["projection"]["source_revision"]["presentation"]["outstanding"]
        seq = tx.record(case, kind="retry", actor=owner, reason_code="OUTPUT_TRUNCATED")
        tx.enqueue(case, owner, seq)
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        assert "exits" not in checkpoint(tx, case, owner)
        assert "E1" in material_delivered(tx, case, owner)
        assert tx.pending(case, owner) and tx.history(case, owner)
        other = sibling.agent_id
        assert "exits" not in checkpoint(tx, case, other)
        assert not material_delivered(tx, case, other)
        assert not sibling.workspace.pending(tx) and not sibling.workspace.history(tx)
        view = load_context(
            tx, case, other, roles, hooks["authorize"], hooks["resolve"], hooks["project"]
        )
        assert "private-value" not in str(view) and not view["events"]
        assert tx.span(case, "E1") is not None
        raw = tx.observation(case, "O1").raw_output_refs[0]
        interval = (0, raw.captured_bytes)
        assert new_bytes(tx, case, owner, "O1", raw, interval) == 0
        assert new_bytes(tx, case, other, "O1", raw, interval) == raw.captured_bytes


@pytest.mark.parametrize(
    "failure", [
        "checkpoint", "capacity", "model", "tool", "sync_timeout", "io_timeout",
        "storage", "io_storage", "budget", "deadline",
    ],
)
async def test_failure_boundary_and_unbound_inform(tmp_path, monkeypatch, failure):
    from test_runtime_evaluation import GDA, HVA, WAIT, diagnose, inconclusive
    from test_runtime_evaluation import CASE as case

    from anthill.host import loop
    from anthill.host.exceptions import BudgetExceeded, ModelCallFailed

    store = SQLiteDomainStore(tmp_path / "failure.db")
    load, prepare, reserve = loop.load_context, loop.prepare, loop.reserve

    def load_input(tx, cid, actor, *args):
        if failure == "checkpoint" and actor == "A2":
            raise ContractViolation("CONTEXT_CHECKPOINT_INVALID")
        return load(tx, cid, actor, *args)

    def prepare_input(tx, cid, actor, *args, **kwargs):
        if failure == "deadline" and actor == "A2":
            raise ModelCallFailed("LLM_CASE_DEADLINE", stage="BEFORE_DISPATCH")
        if failure == "capacity" and actor == "A2":
            raise ModelCallFailed("NO_INPUT_CAPACITY", stage="BEFORE_DISPATCH")
        return prepare(tx, cid, actor, *args, **kwargs)

    def reserve_input(tx, cid, *args, **kwargs):
        if failure == "budget" and tx.relations(cid):
            raise BudgetExceeded()
        return reserve(tx, cid, *args, **kwargs)

    monkeypatch.setattr(loop, "load_context", load_input)
    monkeypatch.setattr(loop, "prepare", prepare_input)
    monkeypatch.setattr(loop, "reserve", reserve_input)
    if failure == "storage":
        from anthill.host import runtime

        validate = runtime.validate_runtime_input

        def validate_wire(store, cid, context, *args, **kwargs):
            if context["capability"] == HVA:
                raise sqlite3.OperationalError("shared database unavailable")
            return validate(store, cid, context, *args, **kwargs)

        monkeypatch.setattr(runtime, "validate_runtime_input", validate_wire)
    if failure in {"io_timeout", "io_storage"}:
        from anthill.host import executor

        async def failed_read():
            if failure == "io_storage":
                raise sqlite3.OperationalError("shared database unavailable")
            raise TimeoutError

        def prepare_read(*args, **kwargs):
            return failed_read, lambda tx, value, error: None

        monkeypatch.setattr(executor, "read_observation", prepare_read)
    if failure in {"tool", "sync_timeout"}:
        from anthill.host import executor

        def broken(*args, **kwargs):
            if failure == "sync_timeout":
                raise TimeoutError
            raise RuntimeError("local tool failure")

        monkeypatch.setattr(executor, "query_structure", broken)
    calls, attempts = [], []

    def respond(ctx):
        if ctx["capability"] == HVA:
            if ctx["instance_handle"] == "A3":
                assert ctx["inbound"] == ["Q2"]
                assert ctx["events"][0]["message"]["hypothesis"] == "H1@2"
                return [inconclusive("Q2", "The revised path lacks independent observations.")]
            if failure == "model":
                import httpx

                return httpx.Response(401, json={"error": "invalid credentials"})
            if failure in {"io_timeout", "io_storage"}:
                assert not attempts
                attempts.append(ctx)
                return [("read_observation", {"purpose": "Verify output.", "observation": "O1"})]
            assert failure in {"tool", "sync_timeout"}
            return [("query_topology", {"purpose": "Check links."})]
        assert ctx["capability"] == GDA
        calls.append(ctx)
        if len(calls) == 1:
            return [("inform", {"receiver": HVA, "note": "Unassigned"}),
                    ("update_hypothesis", {"hypotheses": [
                        {"mechanism": "A local condition blocks the operation."}]})]
        if len(calls) == 2:
            with store.transaction(write=False) as tx:
                assert len(tx.instances(case)) == 1
            assert ctx["projection"]["feedback"][0]["reason_code"] == "TARGET_UNAVAILABLE"
            return [("request", {"receiver": HVA, "hypothesis": "H1"}), WAIT]
        if len(calls) == 3:
            notice = ctx["events"][0]["system"]
            assert notice["outcome"] == "FAILED"
            assert notice["reason_code"] == "VERIFICATION_UNAVAILABLE"
            assert notice["can_request_again"] is True
            assert "No REPORT" in notice["guidance"] and "unverified" in notice["guidance"]
            return [("update_hypothesis", {"hypotheses": [
                {"ref": "H1@1", "mechanism": "Changed path."}]})]
        if len(calls) == 4:
            return [("request", {"receiver": HVA, "hypothesis": "H1@2"}), WAIT]
        if len(calls) == 5:
            report = ctx["events"][0]["message"]
            assert (report["request_id"], report["sender"]) == ("Q2", "A3")
            with store.transaction(write=False) as tx:
                assert tx.instances(case)["A2"]["status"] == "DONE"
                assert not tx.relations(case)
                assert [(e["request_id"], e["outcome"]) for e in tx.diagnosis_events(case)
                        if e["kind"] == "closed"] == [("Q1", "FAILED"), ("Q2", "REPORTED")]
            return [("save_diagnosis", {"kind": "ABSTAIN", "reason": "Insufficient evidence."})]
        return [("finish_diagnosis", {"results": ["R1"], "note": "No verified cause."})]

    result, _ = await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        assert not tx.relations(case)
        assert all(row["status"] == "DONE" for row in tx.instances(case).values())
        if failure in {"storage", "io_storage"}:
            assert result.termination["reason_code"] == "STORAGE_ERROR"
            assert len(calls) == 2
            if failure == "storage":
                assert any(e["kind"] == "not_dispatched" for e in tx.diagnosis_events(case))
            assert not any(e["kind"] == "agent_failed" for e in tx.diagnosis_events(case))
        elif failure == "deadline":
            assert result.termination["reason_code"] == "CASE_DEADLINE_REACHED"
        elif failure == "budget":
            assert result.termination["reason_code"] == "BUDGET_EXHAUSTED"
        else:
            assert result.status == "ABSTAINED"
            [failed] = [e for e in tx.diagnosis_events(case) if e["kind"] == "agent_failed"]
            assert tx.instances(case)[failed["actor"]]["capability"] == HVA
