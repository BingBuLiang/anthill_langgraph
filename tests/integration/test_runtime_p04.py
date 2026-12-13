"""Malformed SDK actions, constrained closure and a known unsupported source."""

import pytest
from test_p4_a_2_vertical_slices import RecordEnvironment
from test_runtime_evaluation import CASE, diagnose
from test_runtime_p2a import ABSTAIN, finish

from anthill.host.resources import BudgetResource
from anthill.case.records import CaseStatus
from anthill.host.exceptions import ModelCallFailed
from anthill.host.native_tools import tool_arguments
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ('{"k":1,"k":2}', "duplicate_json_key"),
        ('{"k":{"x":1,"x":2,}}', "duplicate_json_key"),
        ('{"k":NaN}', "json_invalid"),
        ('{"k":1e999}', "json_invalid"),
        ('{"k": [1,,]}', "json_invalid"),
        ('{"k": [1,]', "json_invalid"),
        ('{"required":,}', "json_invalid"),
        ("[]", "ARGUMENT_OBJECT_REQUIRED"),
    ],
)
def test_unrecoverable_native_arguments(value, code):
    call = {"function": {"name": "evaluate", "arguments": value}}
    with pytest.raises(ModelCallFailed) as failure:
        tool_arguments(call, {"evaluate"})
    assert failure.value.code == code


@pytest.mark.parametrize("plain_text", [True, False])
async def test_terminal_choice_preserves_budget_and_missing_e_gate(
    tmp_path, monkeypatch, plain_text
):
    store = SQLiteDomainStore(tmp_path / "choice.db")

    def respond(ctx):
        feedback = ctx["workbench"]["feedback"]
        return [finish(feedback)] if feedback else [ABSTAIN]

    def rewrite(ctx, payload):
        if plain_text and ctx["workbench"]["feedback"]:
            payload["choices"][0].update(
                finish_reason="stop",
                message={
                    "role": "assistant",
                    "content": "I have finished.",
                },
            )

    result, wires = await diagnose(
        store,
        monkeypatch,
        respond,
        quotas={BudgetResource.LLM_CALL: 2},
        wire_reply=rewrite,
    )
    assert len(wires) == 2
    assert result.status == (CaseStatus.STOPPED if plain_text else CaseStatus.ABSTAINED)
    with store.transaction(write=False) as tx:
        assert tx.budget(CASE, "execution")[1].used[BudgetResource.LLM_CALL] == 2
        assert not tx.evidence(CASE)
        assert (tx.get(CASE).diagnosis_result is None) == plain_text


async def test_unsupported_bgp_view_is_reported_by_real_execution(tmp_path, monkeypatch):
    env = RecordEnvironment()
    store = SQLiteDomainStore(tmp_path / "unsupported.db")
    original = env.adapter.read
    unavailable = "BGP_PRE_POLICY_VIEW_UNAVAILABLE"

    async def unavailable_view(request):
        observation = await original(request)
        return observation.model_copy(update={"normalization_error": unavailable})

    monkeypatch.setattr(env.adapter, "read", unavailable_view)
    read = {
        "device": "EXAMPLE",
        "operation": "READ_BGP_ROUTE",
        "scope": {"vrf": "default", "afi_safi": "ipv4", "table": "adj_rib_in_pre_policy"},
        "args": {"peer": "192.0.2.6", "prefix": "192.0.2.0/24"},
        "purpose": "Determine whether the fixture exposes the pre-policy view.",
    }
    turns = 0

    def respond(ctx):
        nonlocal turns
        turns += 1
        work = ctx["workbench"]
        if turns == 1:
            return [("read_network", read)]
        if turns == 2:
            [row] = work["feedback"]
            assert row["result"]["request"]["args"]["peer"] == "192.0.2.6"
            assert row["result"]["evidence_status"] == "INCOMPLETE"
            return [("read_network", read | {"refresh_reason": "Repeat the unsupported view."})]
        if turns == 3:
            errors = {row.get("normalization_error") for row in work["observation_summary"]}
            assert errors == {unavailable}
            return [ABSTAIN]
        return [finish(work["feedback"])]

    result, _ = await diagnose(store, monkeypatch, respond, environment=env)
    # 设备不支持某个 BGP 视图属于真实执行结果：重复请求仍会真正下发，
    # Host 不再按历史观测提前替 Agent 拒绝。
    assert result.status is CaseStatus.ABSTAINED and len(env.adapter.calls) == 2
    with store.transaction(write=False) as tx:
        assert [row.normalization_error for row in tx.observations(CASE)] == [
            unavailable, unavailable
        ]
