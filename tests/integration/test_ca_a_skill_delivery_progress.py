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

SCOPING = "diagnosis.scoping"
SKILL = "diagnostic.l3_reachability"


class AdvisoryEnvironment(OfflineEnvironment):
    def gateway(self, **kwargs):
        # Skill catalog applicability needs deployed platform metadata, not a physical read.
        return SimpleNamespace(
            device_platforms={"EXAMPLE": "frr"}, supports_cli=False,
        )


@pytest.mark.parametrize("kind", ["catalog", "load", "repeated"])
async def test_scoping_skill_information_is_available_without_forcing_an_action(
    kind, tmp_path, monkeypatch
):
    store = SQLiteDomainStore(tmp_path / "skills.db")
    submitted = []
    turns = 0
    query = ("load_skill", {"query": "reachability"})
    load = ("load_skill", {"skill_id": SKILL})

    def respond(context):
        nonlocal turns
        turns += 1
        assert context["capability"] == SCOPING
        if turns == 1:
            return [query] if kind == "catalog" else [load]
        if turns == 2:
            [first] = feedback_from_wire(context, submitted[-1])
            result = first["result"]
            assert first["outcome"] == "EXECUTED"
            if kind == "catalog":
                assert result["status"] == "CATALOG_SEARCHED"
                assert any(item["skill_id"] == SKILL for item in result["matching_skills"])
            else:
                assert result["status"] == "LOADED"
                assert result["skill_id"] == SKILL and result["content"]
            if kind == "repeated":
                return [load]
        if kind == "repeated" and turns == 3:
            [second] = feedback_from_wire(context, submitted[-1])
            assert second["result"]["status"] == "ALREADY_VISIBLE"
            assert "content" not in second["result"]
            [visible] = context["projection"]["loaded_skills"]
            assert visible["skill_id"] == SKILL
            assert "content_digest" not in str(submitted[-1]["messages"])
            assert sum('"skill_id"' in m["content"] and '"content":' in m["content"]
                       for m in submitted[-1]["messages"] if m["role"] == "tool") == 1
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
            if event.get("name") == "load_skill" and event["result"]["status"] == "LOADED"
        ]
        assert len(loaded) == {"catalog": 0, "load": 1, "repeated": 1}[kind]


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
    calls.append(("load_skill", {"skill_id": "test.0", "section": "details"}))

    def respond(ctx):
        if len(submitted) == 1:
            return calls
        return [WAIT]

    _, contexts = await diagnose(
        store, monkeypatch, respond, submitted=submitted, environment=AdvisoryEnvironment()
    )
    results = [row["result"] for row in feedback_from_wire(contexts[1], submitted[1])]
    assert len(results) == 14
    for i, result in enumerate(results[:-1]):
        assert result["content"] == str(i) + "A" * 6300
        assert result["status"] == "LOADED"
    assert results[-1]["skill_version"] == "1"
    assert results[-1]["reference_version"] == "7"
    assert results[-1]["content"] == "B" * 4600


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
                ("load_skill", {"skill_id": "vendor.frr", "section": "ospf"}),
                ("load_skill", {"query": "ospf", "section": "adjacency"}),
                ("load_skill", {"skill_id": SKILL, "query": "test"}),
                ("load_skill", {"skill_id": SKILL, "section": "../ospf"}),
                ("load_skill", {"skill_id": "unknown"}),
            ]
        return [WAIT]

    _, contexts = await diagnose(
        store, monkeypatch, respond, submitted=submitted, environment=Mixed()
    )
    loaded, bad_section, ambiguous, missing, unknown = feedback_from_wire(contexts[1], submitted[1])
    assert bad_section["outcome"] == ambiguous["outcome"] == "REJECTED"
    assert missing["result"]["status"] == "SECTION_NOT_FOUND"
    assert unknown["result"]["status"] == "NOT_FOUND"
    value = loaded["result"]
    if version == "9.0":
        assert value["status"] == "PLATFORM_INAPPLICABLE" and "content" not in value
        assert value["applicability_status"] == "PLATFORM_MATCH_VERSION_MISMATCH"
    else:
        assert value["status"] == "LOADED" and value["content"]
        assert value["version_verified"] == (version == "8.4")
        assert value["skill_version"] == "1.2.0" and value["reference_version"] == "1.1.0"


async def test_skill_load_recovers_when_original_body_cannot_be_projected(tmp_path, monkeypatch):
    from anthill.context import history

    original = history._project_skill_result
    hidden = set()

    def withhold_first(result, call, visible, turn, ordinal):
        if not hidden:
            hidden.add(turn)
        if turn in hidden:
            return {"status": "HISTORICAL_SOURCE_UNAVAILABLE"}
        return original(result, call, visible, turn, ordinal)

    monkeypatch.setattr(history, "_project_skill_result", withhold_first)
    submitted = []
    store = SQLiteDomainStore(tmp_path / "restore.db")
    load = ("load_skill", {"skill_id": SKILL})

    def respond(ctx):
        view = ctx["projection"]
        if len(submitted) == 1:
            return [load]
        if len(submitted) == 2:
            assert not view.get("loaded_skills")
            assert view["feedback"][0]["result"]["status"] == "HISTORICAL_SOURCE_UNAVAILABLE"
            return [load]
        if len(submitted) == 3:
            result = view["feedback"][0]["result"]
            assert result["status"] == "LOADED" and result["content"]
            assert view["loaded_skills"][0]["skill_id"] == SKILL
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=submitted, environment=AdvisoryEnvironment())
    assert len(submitted) >= 3
