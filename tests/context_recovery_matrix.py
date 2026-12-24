"""Opt-in §16.5 check using existing offline cases. From the project root, run

.venv/bin/python -m pytest -q -p tests.context_recovery_matrix \
  tests/integration/test_{agent_tool_interface_consolidation,ca_a_return_only_projection}.py \
  tests/integration/test_{ca_a_skill_delivery_progress,context_baseline,context_second_pass}.py \
  tests/integration/test_{evidence_lifecycle,p2_material_visibility,structural_rca}.py \
  tests/integration/test_diagnostic_ledger.py::test_handoff_batch_and_replay \
  tests/integration/test_communication_v2.py::test_separate_requests_invalid_reports_and_inform \
  tests/integration/test_communication_v2.py::test_new_version_opens_another_request_and_cancel_is_local
"""


from json import loads

import pytest

from anthill.context.checkpoint import _compact, _record, checkpoint
from anthill.context.recall import _interaction_rows, _page_key, interaction_page, turn_refs
from anthill.host import executor
from anthill.infrastructure.storage.sqlite_store import DomainTransaction
from anthill.tools.registry import registered_foldable


def _foldable_registration():
    from anthill.agents.registry import AgentRoleRegistry
    from anthill.evidence.observations import ContextEpochs
    from anthill.host.executor import runtime_hooks

    runtime_hooks(
        roles=AgentRoleRegistry.from_package(), read_gateway=None, store=None,
        epochs=ContextEpochs(config_epoch="cfg", state_epoch="state"),
    )
    return set(registered_foldable())


@pytest.fixture(scope="session", autouse=True)
def verify_recovery():
    missing = _foldable_registration()
    hooks = executor.history_hooks
    end_turn = DomainTransaction.end_turn
    last = {}

    def observe(**options):
        project, message, interaction = hooks(**options)

        def check(tx, case, actor, history, structure, **kwargs):
            last[case, actor] = check, structure
            output = project(tx, case, actor, history, structure, **kwargs)
            view = output[0]
            for turn, sequence, start, end in view["_units"]:
                actions = tx.actions(case, turn)
                wanted = [
                    i
                    for i, a in enumerate(actions)
                    if a["name"] in missing and a["outcome"] in {"EXECUTED", "ACCEPTED"}
                ]
                if not wanted:
                    continue
                batch = view["native_history"][start:end]
                packed = _record(turn, sequence, batch)
                if not packed:
                    continue
                compact = _compact(packed[0])
                rows = interaction(tx, case, actor, turn, structure)
                pages = _interaction_rows(rows)
                locator = [0, _page_key(case, actor, turn, pages, 0), len(rows)]
                refs = turn_refs(tx, case, actor)
                page = interaction_page(case, actor, turn, rows, locator, short_ref=refs[turn])
                if not page or page["remaining"]:
                    continue
                assert page["ref"] == refs[turn]
                restored = [r for r in page["actions"] if "name" in r]
                reply = tx.turn(case, turn)[1]
                assert reply == batch[0]
                if reply.get("content"):
                    assert {"assistant": reply["content"]} in page["actions"]
                assert len(restored) == len(actions)
                for i in wanted:
                    original = actions[i]
                    item = restored[i]
                    if item.get("status") == "HISTORICAL_SOURCE_UNAVAILABLE":
                        continue
                    folded = compact["actions"][i]
                    assert (
                        packed[0]["actions"][i]["arguments"]
                        == reply["tool_calls"][i]["function"]["arguments"]
                    )
                    args = loads(packed[0]["actions"][i]["arguments"])
                    if original["name"] == "recall_context" and args["ref"] in refs:
                        args["ref"] = refs[args["ref"]]
                    assert item["arguments"] == args
                    for field in ("name", "outcome"):
                        assert item[field] == folded[field] == original[field]
                    result = original.get("result")
                    if isinstance(result, dict):
                        if original["name"] == "search_observations" and (
                            "match_locations" in result
                        ):
                            assert [m["line"] for m in item["result"]["matches"]] == [
                                loc["restore"]["line"] for loc in result["match_locations"]
                            ]
                            assert "scanned_range" not in item["result"]
                            if not result.get("_other_sources"):
                                assert item["result"]["observation"] == result["observation_id"]
                        elif "observation_id" in result:
                            assert item["result"]["observation_id"] == result["observation_id"]
                        for k in (
                            "status",
                            "evidence_refs",
                            "message_id",
                            "request_id",
                            "version",
                            "claims",
                            "hypotheses",
                            "byte_range",
                            "truncated",
                            "negative_proof",
                            "skill_version",
                        ):
                            if k in result and result[k] is not None:
                                assert item["result"][k] == result[k]
                    elif result is not None:
                        assert item["result"] == result
                    missing.discard(original["name"])
            return output

        return check, message, interaction

    def finish(tx, case, turn):
        end_turn(tx, case, turn)
        # HANDOFF and FINISH can end the actor’s session. Inspect the closed journal in place.
        terminal = {"finish_diagnosis", "handoff"} & missing
        if terminal:
            for action in tx.actions(case, turn):
                if action["name"] in terminal and action["outcome"] == "ACCEPTED":
                    actor = action["actor"]
                    if (case, actor) in last:
                        check, structure = last[case, actor]
                        check(
                            tx,
                            case,
                            actor,
                            tx.history(case, actor),
                            structure,
                            state=checkpoint(tx, case, actor),
                        )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(executor, "history_hooks", observe)
        patch.setattr(DomainTransaction, "end_turn", finish)
        yield
    assert not missing
