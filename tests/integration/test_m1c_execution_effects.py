"""M1-C verification: registration-driven folding and feedback field independence."""

from test_context_second_pass import fit, results

from anthill.host import executor
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.knowledge import tools as skill_tools
from anthill.tools.feedback import action_feedback
from tests.archive_fixture import archive_case

SKILL = "diagnostic.l3_reachability"


def test_foldable_is_registration_metadata_not_checkpoint_whitelist():
    import anthill.context.checkpoint as checkpoint_module
    from anthill.agents.registry import AgentRoleRegistry
    from anthill.evidence.observations import ContextEpochs
    from anthill.host.executor import runtime_hooks
    from anthill.tools.registry import registered_foldable, tool_metadata

    assert not hasattr(checkpoint_module, "_FOLDABLE")
    hooks = runtime_hooks(
        roles=AgentRoleRegistry.from_package(), read_gateway=None, store=None,
        epochs=ContextEpochs(config_epoch="cfg", state_epoch="state"),
    )
    tools = hooks["tools"]
    assert tool_metadata(tools["load_skill"])["foldable"] is True
    assert tool_metadata(tools["load_skill"])["resident_fields"] == ("content",)
    assert not tool_metadata(tools["retract_relation"]).get("foldable")
    declared = registered_foldable()
    assert {"load_skill", "read_observation", "read_cli", "record_evidence",
            "request", "wait", "finish_diagnosis"} <= declared
    assert "retract_relation" not in declared


class RenamedFeedback(skill_tools.LoadSkillFeedback):
    body_text: str | None = None


async def test_m1c_renamed_feedback_field_folds_and_restores(tmp_path, monkeypatch):
    class RenamedTool(skill_tools.LoadSkillTool):
        resident_fields = ("body_text",)
        foldable = True

        def execute(self, arguments, context):
            feedback = super().execute(arguments, context)
            return RenamedFeedback(
                status=feedback.status, message=feedback.message, errors=feedback.errors,
                skill_id=feedback.skill_id, body_text=feedback.content,
            )

    monkeypatch.setattr(executor, "LoadSkillTool", lambda: RenamedTool())
    store = SQLiteDomainStore(tmp_path / "renamed.db")
    _, call, context, actor, hooks = archive_case(store)
    first = await call("load_skill", skill_id=SKILL)
    feedback = action_feedback(first)
    assert feedback["status"] == "LOADED" and feedback["body_text"]
    assert "content" not in feedback
    original = feedback["body_text"]
    await call("query_topology")
    initial = context()
    reduced = fit(store, actor, initial, hooks["project"], 100000, rejected=True)
    view = reduced["projection"]
    assert view["resident_material"][0]["body_text"] == original
    action = view["history_index"][0]["actions"][0]
    assert action["status"] == "LOADED" and "body_text" not in action
    assert "content_digest" not in str(view)
    await call("recall_context", ref=first["turn"])
    recalled = results(context())[-1]["result"]["actions"][-1]
    assert recalled["body_text"] == original


def test_history_projection_reads_result_facts_not_tool_names():
    from anthill.context.history import _project_feedback, _public_action

    event = {
        "kind": "action", "actor": "A", "name": "custom_write", "outcome": "EXECUTED",
        "result": {
            "status": "PARTIAL",
            "request": {"internal": True},
            "_operations": [
                {"path": "nodes[0]", "ok": True, "changed": True, "private": 1},
                {"path": "edges[1]", "ok": False, "code": "DUPLICATE_EDGE", "private": 2},
            ],
        },
    }
    public = _public_action(event)["result"]
    assert "request" not in public and "_operations" not in public
    assert public["changes"] == [
        {"path": "nodes[0]", "ok": True, "changed": True},
        {"path": "edges[1]", "ok": False, "code": "DUPLICATE_EDGE"},
    ]
    assert public["guidance"].startswith("Kept successful changes.")

    empty = {"kind": "action", "actor": "A", "name": "custom_write",
             "outcome": "EXECUTED", "result": {"evidence_refs": []}}
    assert _project_feedback(empty)["result"]["message"] == "No new evidence was created."

    reused = {"kind": "action", "actor": "A", "name": "custom_request",
              "outcome": "ACCEPTED", "reused": True}
    assert _project_feedback(reused)["status"] == "UNCHANGED"


def test_repetition_feedback_already_visible_reason_uses_delivery_fact():
    import json as _json
    from anthill.context.feedback import repetition_feedback

    def exchange(turn, name, arguments, result):
        return (
            {"tool_calls": [{"id": turn, "function": {"name": name,
                                                      "arguments": _json.dumps(arguments)}}]},
            [{"turn": turn, "name": name, "outcome": "EXECUTED", "result": result}],
        )

    first = repetition_feedback([
        exchange("a", "custom_read", {"selector": "x"}, {"raw_delivery": "ALREADY_VISIBLE"}),
        exchange("b", "custom_read", {"selector": "x"}, {"raw_delivery": "ALREADY_VISIBLE"}),
    ])
    assert first["status"] == "ALREADY_VISIBLE"
    assert "first window" in first["reason"]
    same = repetition_feedback([
        exchange("a", "custom_read", {"selector": "y"}, {"status": "ALREADY_VISIBLE"}),
        exchange("b", "custom_read", {"selector": "y"}, {"status": "ALREADY_VISIBLE"}),
    ])
    assert same["status"] == "ALREADY_VISIBLE"
    assert "same material" in same["reason"]


def test_identical_feedback_with_different_execution_effect_changes_control():
    import json as _json
    from anthill.context.feedback import repetition_feedback

    actor = "diagnosis.general"
    feedback = {"status": "SAVED", "result_ref": "R1"}

    def exchange(turn):
        return (
            {"tool_calls": [{"id": turn, "function": {
                "name": "custom_write", "arguments": _json.dumps({"ref": "R1"})}}]},
            [{"turn": turn, "ordinal": 0, "name": "custom_write",
              "outcome": "EXECUTED", "feedback": feedback}],
        )

    history = [exchange(turn) for turn in "abc"]
    actions = [dict(row, kind="action", actor=actor) for _, [row] in history]
    saved = dict(kind="result_proposed", actor=actor, ref="R1",
                 proposal={"basis": ["E1"], "hypothesis": "hyp:a@1"})
    delivery = dict(kind="material_delivered", actor=actor, refs=["E1"])

    def detect(*changes):
        log = [saved, actions[0], actions[1], *changes, actions[2]]
        return repetition_feedback(history, journal=log, actor=actor)

    # Same public feedback: without a new execution fact the calls are a repeated series.
    assert detect()["count"] == 3
    # The same feedback after an actual new delivery is no longer a repeated no-op series.
    assert detect(delivery) is None


async def test_m1c_renamed_feedback_keeps_runtime_control_and_persistence(tmp_path, monkeypatch):
    import json as _json
    from test_ca_a_skill_delivery_progress import AdvisoryEnvironment
    from test_runtime_evaluation import CASE, WAIT, diagnose

    class RenamedTool(skill_tools.LoadSkillTool):
        resident_fields = ("body_text",)
        foldable = True

        def execute(self, arguments, context):
            feedback = super().execute(arguments, context)
            return RenamedFeedback(
                status=feedback.status, message=feedback.message, errors=feedback.errors,
                skill_id=feedback.skill_id, body_text=feedback.content,
            )

    async def run_snapshot(renamed, label):
        store = SQLiteDomainStore(tmp_path / f"{label}.db")
        submitted = []
        load = ("load_skill", {"skill_id": SKILL})

        def respond(ctx):
            return [load] if len(submitted) <= 3 else [WAIT]

        with monkeypatch.context() as m:
            if renamed:
                m.setattr(executor, "LoadSkillTool", lambda: RenamedTool())
            result, wires = await diagnose(
                store, m, respond, environment=AdvisoryEnvironment(),
                root="diagnosis.scoping", submitted=submitted,
            )
        controls = [
            {key: ctx.get(key) for key in (
                "stall_feedback", "remaining_budget", "handoff", "report_opportunity", "backlog",
            )}
            for ctx in wires
        ]
        with store.transaction(write=False) as tx:
            invoked = [
                {key: event.get(key) for key in (
                    "no_progress_rounds", "blocked_rounds", "read_guard", "selected",
                )}
                for event in tx.diagnosis_events(CASE) if event.get("kind") == "invoked"
            ]
            actions = [
                (event["name"], event["outcome"], event.get("reason_code"))
                for event in tx.diagnosis_events(CASE) if event.get("kind") == "action"
            ]
            observations = len(tx.observations(CASE))
            spans = len(tx.spans(CASE, limit=-1))
        return result.status, controls, invoked, actions, observations, spans

    canonical = await run_snapshot(False, "canonical")
    renamed = await run_snapshot(True, "renamed")
    assert canonical == renamed
    assert [action[:2] for action in renamed[3][:4]] == [
        ("load_skill", "EXECUTED"), ("load_skill", "EXECUTED"),
        ("load_skill", "EXECUTED"), ("wait", "ACCEPTED"),
    ]
    assert renamed[1][3]["stall_feedback"]["reason_code"] == "SCOPING_STALLED"
    assert renamed[4] == 0 and renamed[5] == 0
