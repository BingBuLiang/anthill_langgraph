"""Opt-in §16.5 check using existing offline cases. From the project root, run

.venv/bin/python -m pytest -q -p tests.context_recovery_matrix \
  tests/integration/test_{agent_tool_interface_consolidation,ca_a_return_only_projection}.py \
  tests/integration/test_{ca_a_skill_delivery_progress,context_baseline,context_second_pass}.py \
  tests/integration/test_{evidence_lifecycle,p2_material_visibility,structural_rca}.py \
  tests/integration/test_communication_v2.py::test_separate_requests_invalid_reports_and_inform \
  tests/integration/test_communication_v2.py::test_new_version_opens_another_request_and_cancel_is_local
"""


import pytest

from anthill.context.checkpoint import _FOLDABLE, _compact, _record, checkpoint
from anthill.context.recall import _interaction_rows, _page_key, interaction_page
from anthill.host import executor
from anthill.infrastructure.storage.sqlite_store import DomainTransaction


@pytest.fixture(scope="session", autouse=True)
def verify_recovery():
    missing = set(_FOLDABLE)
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
                page = interaction_page(case, actor, turn, rows, locator)
                if not page or page["remaining"]:
                    continue
                restored = page["interactions"]
                reply = tx.turn(case, turn)[1]
                if not any(r.get("assistant") == reply for r in restored):
                    continue
                assert reply == batch[0]
                for i in wanted:
                    original = actions[i]
                    item = next((r for r in restored if r.get("ordinal") == i), None)
                    if not item or item.get("status") == "HISTORICAL_SOURCE_UNAVAILABLE":
                        continue
                    folded = compact["actions"][i]
                    assert (
                        packed[0]["actions"][i]["arguments"]
                        == reply["tool_calls"][i]["function"]["arguments"]
                    )
                    for field in ("name", "outcome"):
                        assert item[field] == folded[field] == original[field]
                    result = original.get("result")
                    if isinstance(result, dict):
                        for k in (
                            "status",
                            "observation_id",
                            "evidence_refs",
                            "message_id",
                            "request_id",
                            "version",
                            "claims",
                            "hypotheses",
                            "scanned_range",
                            "match_locations",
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
