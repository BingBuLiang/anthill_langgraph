"""Legitimate Skill loads and malformed actions on actual native Runtime wires."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_runtime_evaluation import (
    CASE,
    WAIT,
    OfflineEnvironment,
    diagnose,
    feedback_from_wire,
)

from anthill.agents.registry import AgentRoleRegistry
from anthill.case.records import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY, LoadedSkill, SkillService
from anthill.knowledge.tools import LoadSkillTool
from anthill.tools import ToolContext
from anthill.tools.feedback import action_feedback

SCOPING = "diagnosis.scoping"
SKILL = "diagnostic.l3_reachability"


class AdvisoryEnvironment(OfflineEnvironment):
    def gateway(self, **kwargs):
        # Skill catalog applicability needs deployed platform metadata, not a physical read.
        return SimpleNamespace(
            device_platforms={"EXAMPLE": "frr"}, supports_cli=False,
        )


@pytest.mark.parametrize("kind", ["load", "repeated"])
async def test_scoping_skill_information_is_available_without_forcing_an_action(
    kind, tmp_path, monkeypatch
):
    store = SQLiteDomainStore(tmp_path / "skills.db")
    submitted = []
    turns = 0
    content = None
    load = ("load_skill", {"skill_id": SKILL})

    def respond(context):
        nonlocal turns, content
        turns += 1
        assert context["capability"] == SCOPING
        if turns == 1:
            return [load]
        if turns == 2:
            [first] = feedback_from_wire(context, submitted[-1])
            assert first["name"] == "load_skill"
            assert first["status"] == "LOADED"
            assert first["skill_id"] == SKILL and first["content"]
            assert "result" not in first and "outcome" not in first
            content = first["content"]
            if kind == "repeated":
                return [load]
        if kind == "repeated" and turns == 3:
            [second] = feedback_from_wire(context, submitted[-1])
            assert second["status"] == "LOADED"
            assert second["content"] == content
            assert not context["projection"].get("loaded_skills")
            assert "content_digest" not in str(submitted[-1]["messages"])
            assert sum('"skill_id"' in m["content"] and '"content":' in m["content"]
                       for m in submitted[-1]["messages"] if m["role"] == "tool") == 2
        return [WAIT]

    result, _ = await diagnose(
        store,
        monkeypatch,
        respond,
        environment=AdvisoryEnvironment(),
        root=SCOPING,
        submitted=submitted,
    )
    assert result.status is CaseStatus.STOPPED
    with store.transaction(write=False) as tx:
        assert not tx.observations(CASE)
        loaded = [
            event
            for event in tx.diagnosis_events(CASE)
            if event.get("name") == "load_skill"
            and (action_feedback(event) or {}).get("status") == "LOADED"
        ]
        assert len(loaded) == (1 if kind == "load" else 2)


async def test_thirteen_resources_and_large_section_on_wire(tmp_path, monkeypatch):
    from anthill.host import executor
    from anthill.knowledge.skills import SkillRegistry

    root = tmp_path / "library"
    for index in range(13):
        path = root / str(index)
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text(
            f"---\nskill_id: test.{index}\nkind: diagnostic\nversion: 1\nsummary: doc\n"
            "references:\n  - details\n---\n" + str(index) + "A" * 6300
        )
        (path / "references").mkdir()
        (path / "references/details.md").write_text("---\nversion: 7\n---\n" + "B" * 4600)
    registry = SkillRegistry.from_directory(root)
    monkeypatch.setattr(executor, "DEFAULT_SKILL_REGISTRY", registry)
    store = SQLiteDomainStore(tmp_path / "many.db")
    submitted = []
    calls = [("load_skill", {"skill_id": f"test.{i}"}) for i in range(13)]
    calls.append(("load_skill", {"skill_id": "test.0"}))

    def respond(ctx):
        if len(submitted) == 1:
            return calls
        return [WAIT]

    _, contexts = await diagnose(
        store, monkeypatch, respond, submitted=submitted, environment=AdvisoryEnvironment()
    )
    rows = feedback_from_wire(contexts[1], submitted[1])
    assert len(rows) == 14
    for i, row in enumerate(rows):
        assert row["status"] == "LOADED"
        assert row["skill_id"] == f"test.{i % 13}"
        assert row["content"] == (
            str(i % 13) + "A" * 6300 + "\n\n---\n\n" + "B" * 4600
        )
        assert "skill_version" not in row and "reference_version" not in row


@pytest.mark.parametrize("fault", ["capacity", "provider", "truncated_call"])
async def test_failed_or_unsent_load_does_not_confirm_text(tmp_path, monkeypatch, fault):
    import httpx

    store = SQLiteDomainStore(tmp_path / "failure.db")
    submitted = []

    def count(messages, tools):
        return 8192 if fault == "capacity" and any(m["role"] == "tool" for m in messages) else 20

    def respond(ctx):
        if len(submitted) == 1:
            return [("load_skill", {"skill_id": SKILL})]
        return [WAIT]

    def alter(ctx, payload):
        if fault == "truncated_call" and len(submitted) == 1:
            payload["choices"][0]["finish_reason"] = "length"
            payload["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = (
                '{"skill_id":'
            )

    if fault == "provider":
        original = httpx.MockTransport.handle_async_request

        async def fail(self, request):
            if b'"role":"tool"' in request.content.replace(b" ", b""):
                raise httpx.ConnectError("offline fault", request=request)
            return await original(self, request)

        monkeypatch.setattr(httpx.MockTransport, "handle_async_request", fail)
    await diagnose(
        store,
        monkeypatch,
        respond,
        submitted=submitted,
        wire_reply=alter,
        provider_options={"provider_input_token_count": count},
        environment=AdvisoryEnvironment(),
    )
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        loads = [e for e in events if e.get("name") == "load_skill"]
        assert len(loads) == (0 if fault == "truncated_call" else 1)
        if loads:
            assert len(submitted) == 1
            assert not any(
                [loads[0]["turn"], 0] in e["payload"].get("acknowledged_feedback", ())
                for e in events
                if e["kind"] == "provider_response"
            )
        assert not any(e["kind"] == "material_delivered" for e in events)
        if fault == "capacity":
            assert any(e.get("reason_code") == "LLM_INPUT_LIMIT" for e in events)
        if fault == "provider":
            assert any(e["kind"] == "provider_failure" for e in events)


@pytest.mark.parametrize("version", [None, "8.4", "9.0"])
async def test_vendor_match_uses_authorized_metadata_and_checks_version(
    tmp_path, monkeypatch, version
):
    class Mixed(OfflineEnvironment):
        directory = SimpleNamespace(
            lab_name="mixed", devices=frozenset({"EXAMPLE", "OTHER"}),
        )

        def gateway(self, **kwargs):
            return SimpleNamespace(
                device_platforms={"EXAMPLE": "frr", "OTHER": "ios"},
                platform_versions={"frr": version},
            )

    submitted = []
    store = SQLiteDomainStore(tmp_path / "vendor.db")

    def respond(ctx):
        if len(submitted) == 1:
            return [
                ("load_skill", {"skill_id": "vendor.frr"}),
                ("load_skill", {"skill_id": SKILL, "query": "test"}),
                ("load_skill", {"skill_id": SKILL, "section": "../ospf"}),
                ("load_skill", {"skill_id": "unknown"}),
                ("load_skill", {"skill_id": SKILL}),
            ]
        return [WAIT]

    _, contexts = await diagnose(
        store, monkeypatch, respond, submitted=submitted, environment=Mixed()
    )
    loaded, bad_query, bad_section, unknown, repeat = feedback_from_wire(
        contexts[1], submitted[1]
    )
    if version == "9.0":
        assert loaded["status"] == "FAILED" and "content" not in loaded
        assert "8.4" in loaded["message"] and "9.0" in loaded["message"]
    else:
        assert loaded["status"] == "LOADED" and loaded["content"]
        assert "skill_version" not in loaded and "reference_version" not in loaded
    assert bad_query["status"] == "FAILED"
    assert bad_query["errors"][0]["path"] == "query"
    assert bad_section["status"] == "FAILED"
    assert bad_section["errors"][0]["path"] == "section"
    assert unknown["status"] == "FAILED" and "skill_catalog" in unknown["message"]
    assert repeat["status"] == "LOADED" and repeat["content"]


async def test_repeated_skill_load_returns_complete_content_again(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "restore.db")
    submitted = []
    load = ("load_skill", {"skill_id": SKILL})
    contents = []

    def respond(ctx):
        view = ctx["projection"]
        if len(submitted) == 1:
            return [load]
        if len(submitted) == 2:
            [first] = feedback_from_wire(ctx, submitted[-1])
            assert first["status"] == "LOADED" and first["content"]
            contents.append(first["content"])
            assert not view.get("loaded_skills")
            return [load]
        if len(submitted) == 3:
            [second] = feedback_from_wire(ctx, submitted[-1])
            assert second["status"] == "LOADED"
            assert second["content"] == contents[0]
            assert not view.get("loaded_skills")
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=submitted,
                   environment=AdvisoryEnvironment())
    assert len(submitted) >= 3


async def test_m1b_load_skill_contract_across_provider_wire_event_and_next_input(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "contract.db")
    submitted = []

    def respond(ctx):
        if len(submitted) == 1:
            return [("load_skill", {"skill_id": SKILL})]
        if len(submitted) == 2:
            [row] = feedback_from_wire(ctx, submitted[-1])
            assert row["status"] == "LOADED" and row["content"]
        return [WAIT]

    await diagnose(
        store,
        monkeypatch,
        respond,
        submitted=submitted,
        environment=AdvisoryEnvironment(),
        root=SCOPING,
    )
    assert len(submitted) >= 2

    # 1. Actual Provider tool schema exposes only the authoritative input model field.
    tools = {item["function"]["name"]: item["function"] for item in submitted[0]["tools"]}
    schema = tools["load_skill"]
    assert schema["description"] == LoadSkillTool.description
    parameters = schema["parameters"]
    assert set(parameters["properties"]) == {"skill_id"}
    assert parameters["required"] == ["skill_id"]
    assert parameters["additionalProperties"] is False
    assert not {"query", "section"} & set(parameters["properties"])

    def tool_results(body):
        return [
            json.loads(message["content"])
            for message in body["messages"] if message["role"] == "tool"
        ]

    # 2. The tool's raw ToolFeedback is the only business payload on the wire.
    [wire_result] = tool_results(submitted[1])
    assert set(wire_result) == {"status", "skill_id", "content"}
    assert wire_result["status"] == "LOADED" and wire_result["skill_id"] == SKILL
    assert wire_result["content"]

    document = DEFAULT_SKILL_REGISTRY.get(SKILL)
    assert document is not None

    class Provider:
        def get(self, skill_id):
            item = DEFAULT_SKILL_REGISTRY.get(skill_id)
            return None if item is None else LoadedSkill(item.metadata.skill_id, item.body)

    raw = LoadSkillTool().execute(
        {"skill_id": SKILL},
        ToolContext(case_id=CASE, agent_id="A1", role=SCOPING, skills=Provider()),
    )
    assert raw.wire() == wire_result

    # 3. Host persistence keeps internal execution fields separate from raw feedback.
    with store.transaction(write=False) as tx:
        [event] = [
            item for item in tx.diagnosis_events(CASE) if item.get("name") == "load_skill"
        ]
    assert event["outcome"] == "EXECUTED"
    assert event["feedback"] == wire_result
    assert event["resident_fields"] == ["content"]
    assert "result" not in event and "_feedback" not in event

    # 4. The next Provider input carries the unchanged ToolFeedback as the tool result.
    assert tool_results(submitted[1])[-1] == raw.wire()
    assert "result" not in wire_result and "outcome" not in wire_result


def test_m1b_load_skill_input_errors_use_public_feedback():
    context = ToolContext(
        case_id=CASE, agent_id="A1", role=SCOPING,
        skills=SkillService(DEFAULT_SKILL_REGISTRY),
    )
    tool = LoadSkillTool()
    cases = [
        ({}, "skill_id"),
        ({"skill_id": "   "}, "skill_id"),
        ({"skill_id": SKILL, "query": "neighbor"}, "query"),
        ({"skill_id": SKILL, "section": "../ospf"}, "section"),
    ]
    for arguments, path in cases:
        feedback = tool.execute(arguments, context).wire()
        assert feedback["status"] == "FAILED"
        assert feedback["errors"][0]["path"] == path
        assert feedback["errors"][0]["message"]
        assert not {"result", "outcome", "reason_code", "detail"} & feedback.keys()


async def test_m1b_load_skill_role_denial_returns_public_feedback(tmp_path, monkeypatch):
    base = AgentRoleRegistry.from_package()
    roles = AgentRoleRegistry([
        replace(role, tool_tags=tuple(tag for tag in role.tool_tags if tag != "load_skill"))
        for role in (base.get(role_id) for role_id in base.ids())
    ])
    store = SQLiteDomainStore(tmp_path / "denied.db")
    submitted = []

    def respond(ctx):
        if len(submitted) == 1:
            return [("load_skill", {"skill_id": SKILL})]
        if len(submitted) == 2:
            [row] = feedback_from_wire(ctx, submitted[-1])
            assert row["status"] == "FAILED" and row["message"]
            assert not {"result", "outcome"} & row.keys()
        return [WAIT]

    await diagnose(
        store,
        monkeypatch,
        respond,
        submitted=submitted,
        environment=AdvisoryEnvironment(),
        roles=roles,
        root=SCOPING,
    )
    with store.transaction(write=False) as tx:
        [event] = [
            item for item in tx.diagnosis_events(CASE) if item.get("name") == "load_skill"
        ]
    assert event["outcome"] == "REJECTED"
    assert event["reason_code"] in {"POLICY_DENIED", "TOOL_NOT_EXPOSED"}
    feedback = action_feedback(event)
    assert feedback["status"] == "FAILED" and feedback["message"]
    assert "result" not in event and "_feedback" not in event


def test_m1b_tool_registry_duplicate_registration_fails_deterministically():
    from anthill.tools.registry import ToolRegistry, register_feedback_tool

    entry = register_feedback_tool(LoadSkillTool(), lambda *_: None)
    registry = ToolRegistry([entry])
    with pytest.raises(ValueError, match="DUPLICATE_TOOL_REGISTRATION: load_skill"):
        registry.register(*entry)
    assert registry["load_skill"] is entry[1]
    with pytest.raises(ValueError, match="DUPLICATE_TOOL_REGISTRATION: load_skill"):
        ToolRegistry([entry, entry])


async def test_m1b_load_skill_malformed_call_uses_public_admission_feedback(
    tmp_path, monkeypatch
):
    store = SQLiteDomainStore(tmp_path / "admission.db")
    submitted = []

    def respond(ctx):
        if len(submitted) == 1:
            return [("load_skill", {"skill_id": SKILL})]
        if len(submitted) == 2:
            [row] = feedback_from_wire(ctx, submitted[-1])
            assert row["status"] == "FAILED"
            assert row["message"]
            assert row["errors"][0]["path"] == "$"
            assert not {"result", "outcome", "reason_code", "detail"} & row.keys()
        return [WAIT]

    def corrupt(ctx, payload):
        if len(submitted) == 1:
            payload["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = (
                '{"skill_id":'
            )

    await diagnose(
        store,
        monkeypatch,
        respond,
        submitted=submitted,
        wire_reply=corrupt,
        environment=AdvisoryEnvironment(),
        root=SCOPING,
    )
    with store.transaction(write=False) as tx:
        [event] = [
            item for item in tx.diagnosis_events(CASE) if item.get("name") == "load_skill"
        ]
    assert event["outcome"] == "REJECTED" and event["reason_code"] == "json_invalid"
    assert event["feedback"]["status"] == "FAILED"
    assert event["feedback"]["errors"][0]["path"] == "$"
    assert "result" not in event and "_feedback" not in event


async def test_m1b_load_skill_resumes_existing_run_with_unchanged_feedback(
    tmp_path, monkeypatch
):
    from anthill.entrypoints.application import VerificationCaseApplication
    from anthill.host import loop

    store = SQLiteDomainStore(tmp_path / "resume.db")
    submitted = []
    resumed = []

    def first(ctx):
        if len(submitted) == 1:
            return [("load_skill", {"skill_id": SKILL})]
        return [WAIT]

    turn = loop._turn
    stopped = False

    async def stop_after_commit(*args, **kwargs):
        nonlocal stopped
        await turn(*args, **kwargs)
        if not stopped:
            stopped = True
            raise RuntimeError("interrupted after load_skill commit")

    with monkeypatch.context() as patch:
        patch.setattr(loop, "_turn", stop_after_commit)
        with pytest.raises(RuntimeError, match="interrupted after load_skill commit"):
            await diagnose(
                store, patch, first, submitted=submitted,
                environment=AdvisoryEnvironment(), root=SCOPING,
            )

    recovered = []

    def second(ctx):
        if recovered:
            return [WAIT]
        [row] = ctx["projection"]["feedback"]
        assert row["name"] == "load_skill"
        assert row["status"] == "LOADED" and row["content"]
        recovered.append(row)
        return [WAIT]

    async def recover(app, command):
        return await app.recover_diagnosis(command.case_id)

    with monkeypatch.context() as patch:
        patch.setattr(VerificationCaseApplication, "start", recover)
        await diagnose(
            store, patch, second, submitted=resumed,
            environment=AdvisoryEnvironment(), root=SCOPING,
        )

    assert len(recovered) == 1 and resumed
    delivered = [
        json.loads(message["content"])
        for message in resumed[0]["messages"] if message["role"] == "tool"
    ]
    assert {
        "status": "LOADED", "skill_id": SKILL, "content": recovered[0]["content"],
    } in delivered
    with store.transaction(write=False) as tx:
        events = [
            item for item in tx.diagnosis_events(CASE) if item.get("name") == "load_skill"
        ]
    assert len(events) == 1
    assert action_feedback(events[0]) == {
        "status": "LOADED", "skill_id": SKILL, "content": recovered[0]["content"],
    }
