"""Legitimate Skill loads and malformed actions on actual native Runtime wires."""

from collections import Counter
from types import SimpleNamespace

import pytest
from test_runtime_evaluation import (
    CASE,
    GDA,
    WAIT,
    OfflineEnvironment,
    diagnose,
    feedback_from_wire,
)

from anthill.case.records import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY

SCOPING = "diagnosis.scoping"
SKILL = "diagnostic.l3_reachability"


class AdvisoryEnvironment(OfflineEnvironment):
    def gateway(self, **kwargs):
        # Skill catalog applicability needs deployed platform metadata, not a physical read.
        return SimpleNamespace(
            device_platforms={"EXAMPLE": "frr"}, supported_operations=frozenset(), supports_cli=False,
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
        assert len(loaded) == {"catalog": 0, "load": 1, "repeated": 2}[kind]


async def test_repeated_invalid_discovery_triggers_scoping_handoff_without_inventing_structure(
    tmp_path,
    monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "malformed.db")
    turns = 0
    captures = []

    def respond(context):
        nonlocal turns
        if context["capability"] == GDA:
            if not captures:
                assert context["events"][0]["message"]["primitive"] == "HANDOFF"
            captures.append(context)
            return [WAIT]
        turns += 1
        if turns > 1:
            [previous] = context["workbench"]["feedback"]
            assert previous["outcome"] == "EXECUTED"
            assert previous["result"]["status"] == "FAILED"
            assert previous["result"]["errors"][0]["path"].startswith("nodes[0]")
        if turns <= 3:
            return [
                (
                    "record_topology",
                    {
                        "sources": ["task:question"], "basis": "unresolved", "note": "Unknown device.",
                        "nodes": [{"subject": {"device": "EXAMPLE"}, "basis_refs": ["span:missing"]}],
                    },
                )
            ]
        return [
            ("handoff", {"receiver": GDA, "content": "No structural assertion was made."}),
            WAIT,
        ]

    menus = []
    result, _ = await diagnose(
        store,
        monkeypatch,
        respond,
        environment=AdvisoryEnvironment(),
        root=SCOPING,
        menus=menus,
    )
    assert result.status is CaseStatus.STOPPED
    assert turns == 4 and captures
    for menu in menus[:3]:
        assert {"record_topology", "correct_topology", "handoff"} <= menu
        assert not {"read_network_state", "read_cli", "list_commands"} & menu
    assert menus[3] == {"handoff"}
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 1
        assert not tx.topology(CASE).nodes
        assert not tx.observations(CASE)


@pytest.mark.parametrize("workbench", [True, False])
async def test_ctbench_skill_discovery_and_load_with_cli_only(tmp_path, monkeypatch, workbench):
    import json
    from pathlib import Path

    from test_runtime_evaluation import HVA

    from anthill.ctbench.client import HTTPReply
    from anthill.ctbench.session import CTBenchEnvironment
    from anthill.host.policy import HostPolicy
    from anthill.network.capabilities import CapabilityRegistry

    class LocalInventory:
        async def request(self, path, payload=None):
            if path == "/ip/health":
                return HTTPReply(200, b'{"status":"ok"}')
            assert path == "/ip/api/agent/get_devices_list"
            devices = sorted(env.command_catalog)
            return HTTPReply(
                200,
                json.dumps(
                    dict(
                        status="success",
                        question_id=37,
                        devices=devices,
                        device_count=len(devices),
                    )
                ).encode(),
            )

    env = CTBenchEnvironment.from_captures(
        LocalInventory(),
        37,
        Path(__file__).resolve().parents[2] / "CTBench_question/37",
    )
    store = SQLiteDomainStore(tmp_path / "ctbench.db")
    submitted = []
    turns = Counter()

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        wire = submitted[-1]
        if n > 5:
            return [WAIT]
        assert any(t["function"]["name"] == "load_skill" for t in wire["tools"])
        assert ctx["skill_catalog"] == DEFAULT_SKILL_REGISTRY.catalog()
        assert len(ctx["skill_catalog"]) == 26
        assert "skill_catalog" not in ctx["workbench"]
        assert "knowledge_slices" not in ctx["workbench"]
        if n == 1:
            assert not ctx["workbench"]["feedback"]
            assert not any(row["role"] == "tool" for row in wire["messages"])
            for meta in DEFAULT_SKILL_REGISTRY.all_metadata():
                assert _body_count(wire, DEFAULT_SKILL_REGISTRY.get(meta.skill_id).body) == 0
            return [("load_skill", {"query": "NAT"})]
        result = feedback_from_wire(ctx, wire)[0]["result"]
        if n == 2:
            assert result["status"] == "CATALOG_SEARCHED"
            match = next(m for m in result["matching_skills"] if m["skill_id"] == SKILL)
            return [("load_skill", {"skill_id": match["skill_id"]})]
        if n == 3:
            assert result["status"] == "LOADED"
            assert "NAT" in result["content"]
            return [("load_skill", {"skill_id": SKILL})]
        if n == 4:
            assert result["status"] == "ALREADY_VISIBLE"
            return [("load_skill", {"skill_id": "diagnostic.ospf", "section": "adjacency"})]
        expected = DEFAULT_SKILL_REGISTRY.load("diagnostic.ospf", "adjacency")
        assert result["content"] == expected.content
        assert result["reference_version"] == expected.reference_version
        assert result["content_digest"] == expected.content_digest
        if actor == SCOPING:
            return [("handoff", {"receiver": GDA, "content": "Verify the observed outage."}), WAIT]
        if actor == GDA:
            return [("request", {"receiver": HVA, "content": "Review protocol knowledge."}), WAIT]
        return [WAIT]

    await diagnose(
        store,
        monkeypatch,
        respond,
        root=SCOPING,
        environment=env,
        capabilities=CapabilityRegistry(()),
        workbench_enabled=workbench,
        host_policy=HostPolicy(
            readable_devices=frozenset(env.command_catalog),
            allowed_operations=frozenset({"READ_CLI"}),
        ),
        question="The client cannot reach 192.0.2.1.",
        submitted=submitted,
    )
    assert all(turns[role] >= 5 for role in (SCOPING, GDA, HVA))
    with store.transaction(write=False) as tx:
        assert not tx.observations(CASE)


def _body_count(wire, body):
    """Include text embedded in message strings as well as native results."""
    import json

    return sum(
        row["content"].count(json.dumps(body, ensure_ascii=False)[1:-1])
        for row in wire["messages"]
        if row.get("content")
    )


@pytest.mark.parametrize("workbench", [True, False])
@pytest.mark.parametrize("batch", [True, False])
async def test_one_body_per_sdk_input(tmp_path, monkeypatch, workbench, batch):
    import json

    store = SQLiteDomainStore(tmp_path / "body.db")
    submitted = []
    other = "diagnostic.ospf"
    a, b = [("load_skill", {"skill_id": key}) for key in (SKILL, other)]
    actions = [[a, a]] if batch else [[a], [b], [a]]
    body = DEFAULT_SKILL_REGISTRY.get(SKILL).body
    other_body = DEFAULT_SKILL_REGISTRY.get(other).body

    def respond(ctx):
        index = len(submitted) - 1
        if index < len(actions):
            return actions[index]
        return [WAIT]

    await diagnose(
        store,
        monkeypatch,
        respond,
        environment=AdvisoryEnvironment(),
        submitted=submitted,
        workbench_enabled=workbench,
    )
    wires = submitted[: len(actions) + 1]
    assert [_body_count(w, body) for w in wires] == [0] + [1] * len(actions)
    assert [_body_count(w, other_body) for w in wires] == ([0, 0] if batch else [0, 0, 1, 1])
    results = [
        json.loads(m["content"])["result"] for m in wires[-1]["messages"] if m["role"] == "tool"
    ]
    assert [r["skill_id"] for r in results] == ([SKILL, SKILL] if batch else [SKILL, other, SKILL])
    assert results[-1]["status"] == "ALREADY_VISIBLE" and "content" not in results[-1]
    assert results[-1]["content_digest"] == results[0]["content_digest"]
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        rows = [e for e in events if e.get("name") == "load_skill"]
        assert len(rows) == len(results)
        for event in rows:
            value = event["result"]
            assert "knowledge_slices" not in value
            assert value["content"] == DEFAULT_SKILL_REGISTRY.get(value["skill_id"]).body
            assert any(
                [event["turn"], event["ordinal"]] in e["payload"].get("acknowledged_feedback", ())
                for e in events
                if e["kind"] == "provider_response" and e["payload"]["actor"] == event["actor"]
            )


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


@pytest.mark.parametrize(
    "scenario",
    ["upgrade", "same_version", "truncated", "orphan", "corrupt", "snapshot", "wrong_id"],
)
async def test_restart_replays_only_verifiable_original_text(tmp_path, monkeypatch, scenario):
    from test_runtime_evaluation import OpenAIStructuredModel, VerificationCaseApplication

    from anthill.host import executor, loop
    from anthill.infrastructure.storage.sqlite_store import DomainTransaction
    from anthill.knowledge.skills import SkillRegistry

    store = SQLiteDomainStore(tmp_path / "restart.db")
    submitted = []
    call = ("load_skill", {"skill_id": SKILL})
    before = DEFAULT_SKILL_REGISTRY.load(SKILL)
    version = before.skill_version if scenario == "same_version" else "2.0"
    current = "Replacement text after restart."
    readable = scenario in {"upgrade", "same_version", "snapshot"}

    def respond(ctx):
        if len(submitted) <= 2:
            return [call]
        return [WAIT]

    original = loop._turn
    record = DomainTransaction.record

    def old_action(tx, case_id, **event):
        if event.get("name") == "load_skill":
            result = event["result"]
            if scenario == "orphan":
                event["result"] = {
                    "status": "REUSED",
                    "skill_id": SKILL,
                    "section_id": "SKILL",
                    "message": "Unverified copy " + before.content,
                }
            elif scenario == "wrong_id":
                result["skill_id"] = "diagnostic.ospf"
            elif scenario == "corrupt":
                result["content"] += "corrupt"
            elif scenario in {"snapshot", "truncated"}:
                event["result"] = {
                    "status": "LOADED",
                    "skill_id": SKILL,
                    "section_id": "SKILL",
                    "knowledge_slices": [
                        {"skill_id": "other", "section_id": "SKILL", "content": "not requested"},
                        {**result, "truncated": scenario == "truncated"},
                    ],
                }
        return record(tx, case_id, **event)

    async def interrupt(*args, **kwargs):
        if submitted:
            raise RuntimeError("restart before feedback")
        return await original(*args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(loop, "_turn", interrupt)
        fault.setattr(DomainTransaction, "record", old_action)
        with pytest.raises(RuntimeError, match="restart before feedback"):
            await diagnose(
                store, monkeypatch, respond, submitted=submitted, environment=AdvisoryEnvironment()
            )
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(CASE)
        assert not any(e.get("payload", {}).get("acknowledged_feedback") for e in journal)
        [saved] = [e for e in journal if e.get("name") == "load_skill"]

    (tmp_path / "SKILL.md").write_text(
        f"---\nskill_id: {SKILL}\nversion: {version}\nkind: diagnostic\nsummary: x\n---\n{current}"
    )
    monkeypatch.setattr(executor, "DEFAULT_SKILL_REGISTRY", SkillRegistry.from_directory(tmp_path))
    restarted = VerificationCaseApplication(
        environment=AdvisoryEnvironment(),
        domain_store=SQLiteDomainStore(store.path),
        root=GDA,
        workbench_enabled=True,
        model_factory=lambda trace, roles: OpenAIStructuredModel(
            trace,
            api_key="mock-restart-credential",
            model=None,
            roles=roles,
            base_url="https://mock.invalid/v1",
            context_limit_tokens=8192,
        ),
    )
    await restarted.recover_diagnosis(CASE)
    import json

    old, new = submitted[1:3]
    assert _body_count(old, current) == 0 and _body_count(old, before.content) == int(readable)
    assert "not requested" not in str(old)
    [historical] = [
        json.loads(m["content"])["result"] for m in old["messages"] if m["role"] == "tool"
    ]
    if readable:
        assert historical["content_digest"] == before.content_digest
        assert historical["skill_version"] == before.skill_version
    else:
        assert historical["status"] == "HISTORICAL_SOURCE_UNAVAILABLE"
        assert "content" not in historical
    assert _body_count(new, current) == 1 and _body_count(new, before.content) == int(readable)
    with store.transaction(write=False) as tx:
        assert saved in tx.diagnosis_events(CASE)


async def test_skill_is_independent_of_cognition_and_cannot_ground_it(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "ground.db")
    submitted = []
    resource = DEFAULT_SKILL_REGISTRY.load(SKILL)
    identifiers = [SKILL, resource.source_ref, resource.content_digest]
    load = ("load_skill", {"skill_id": SKILL})

    def respond(ctx):
        n = len(submitted)
        if n == 1:
            return [load]
        if n == 2:
            return [
                (
                    "record_hypotheses",
                    {
                        "hypotheses": [
                            {"mechanism": "A route could be missing.", "sources": [pin]}
                        ]
                    },
                )
                for pin in identifiers
            ]
        if n == 3:
            return [("record_hypotheses", {"hypotheses": [{"mechanism": "Candidate cause."}]})]
        if n == 4:
            hyp = ctx["workbench"]["feedback"][0]["result"]["hypotheses"][0]
            return [("revise_hypothesis", {"ref": hyp, "mechanism": "Revised candidate."})]
        if n == 5:
            return [load]
        return [WAIT]

    await diagnose(
        store, monkeypatch, respond, submitted=submitted, environment=AdvisoryEnvironment()
    )
    assert len(submitted) >= 6
    for wire in submitted[1:]:
        assert _body_count(wire, resource.content) == 1
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        assert not tx.evidence(CASE) and not tx.observations(CASE)
        proposals = [
            e for e in events if e.get("name") in {"record_hypotheses", "revise_hypothesis"}
        ]
        assert [e["outcome"] for e in proposals] == ["REJECTED"] * 3 + ["EXECUTED"] * 2
        assert all(
            not e["payload"]["relations"] for e in events if e["kind"] == "cognition_committed"
        )


@pytest.mark.parametrize("version", [None, "8.4", "9.0"])
async def test_vendor_match_uses_authorized_metadata_and_checks_version(
    tmp_path, monkeypatch, version
):
    class Mixed(OfflineEnvironment):
        topology = SimpleNamespace(
            lab_name="mixed", devices=frozenset({"EXAMPLE", "OTHER"}), device_capabilities={}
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
