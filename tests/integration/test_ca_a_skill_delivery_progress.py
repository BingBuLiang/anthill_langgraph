"""Legitimate Skill loads and malformed actions on actual native Runtime wires."""

from types import SimpleNamespace

import pytest
from test_runtime_evaluation import (
    CASE,
    WAIT,
    OfflineEnvironment,
    diagnose,
    feedback_from_wire,
)

from anthill.case.records import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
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
