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


async def test_m1c_renamed_feedback_field_folds_and_restores(tmp_path, monkeypatch):
    class RenamedFeedback(skill_tools.LoadSkillFeedback):
        body_text: str | None = None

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
