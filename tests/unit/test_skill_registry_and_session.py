"""Unit tests for SkillRegistry, loading security, and lifecycle (SDO-P2)."""

from __future__ import annotations

from pathlib import Path

import pytest

from anthill.knowledge.skills import (
    DEFAULT_SKILL_REGISTRY,
    MAX_SKILL_FILE_BYTES,
    SkillLoadError,
    SkillRegistry,
    SkillSessionState,
    evaluate_applicability,
    resolve_related_capabilities,
)
from anthill.network.capabilities import READ_BGP_ROUTE, containerlab_capabilities
from anthill.network.cli_policy import DEFAULT_CLI_SAFETY_POLICY, FRR_PLATFORM


def _write_skill(
    root: Path,
    rel_dir: str,
    skill_id: str,
    *,
    kind: str = "vendor",
    os_family: str = "frr",
    os_versions: tuple[str, ...] = ("8.4",),
    refs: tuple[str, ...] = (),
    body: str = "# Skill Body\nAdvisory content.",
    version: str = "1.0.0",
) -> Path:
    d = root / rel_dir
    d.mkdir(parents=True, exist_ok=True)
    ver_lines = "\n".join(f"    - {v}" for v in os_versions) if os_versions else ""
    ref_lines = "\n".join(f"  - {r}" for r in refs) if refs else ""
    fm = (
        f"---\n"
        f"skill_id: {skill_id}\n"
        f"version: {version}\n"
        f"kind: {kind}\n"
        f"summary: Summary for {skill_id}\n"
        f"applicability:\n"
        f"  vendor: frrouting\n"
        f"  os_family: {os_family}\n"
        + (f"  os_versions:\n{ver_lines}\n" if ver_lines else "  os_versions: []\n")
        + "topics:\n  - ospf\n"
        + "related_capabilities:\n  - READ_BGP_ROUTE\n  - NON_EXISTENT_CAP\n"
        + (f"references:\n{ref_lines}\n" if ref_lines else "references: []\n")
        + "---\n\n"
        + body
    )
    p = d / "SKILL.md"
    p.write_text(fm, encoding="utf-8")
    return p


def test_builtin_skills_index_and_metadata() -> None:
    metas = {m.skill_id: m for m in DEFAULT_SKILL_REGISTRY.all_metadata()}
    assert "vendor.frr" in metas
    assert "diagnostic.ospf" in metas
    assert "diagnostic.routing" in metas
    assert "diagnostic.l2_adjacency" in metas
    assert "diagnostic.observation_planes" in metas
    assert "diagnostic.object_identity" in metas
    assert "diagnostic.scope_and_time" in metas
    assert "diagnostic.stp" in metas
    assert "diagnostic.link_aggregation" in metas
    assert "diagnostic.mac_learning" in metas
    assert "diagnostic.arp_nd" in metas
    assert "diagnostic.interface_address" in metas
    assert metas["vendor.frr"].references == ("ospf",)
    assert metas["diagnostic.ospf"].references == ("adjacency", "ospf-cli")


def test_duplicate_skill_id_and_invalid_frontmatter_rejected(tmp_path: Path) -> None:
    _write_skill(tmp_path, "a", "vendor.dup")
    _write_skill(tmp_path, "b", "vendor.dup")
    with pytest.raises(SkillLoadError, match="SKILL_DUPLICATE_ID"):
        SkillRegistry.from_directory(tmp_path)

    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "SKILL.md").write_text("no frontmatter here", encoding="utf-8")
    with pytest.raises(SkillLoadError, match="SKILL_INVALID_FRONTMATTER"):
        SkillRegistry.from_directory(bad)


def test_applicability_and_related_capabilities_boundaries() -> None:
    frr_meta = DEFAULT_SKILL_REGISTRY.get("vendor.frr").metadata  # type: ignore[union-attr]
    # Platform mismatch
    status, verified = evaluate_applicability(
        frr_meta, platforms={"cisco_ios"}, platform_versions={}, protocol_domains={"ospf"}
    )
    assert status == "PLATFORM_MISMATCH"
    assert verified is False

    # Platform match, version unknown (None)
    status_unk, verified_unk = evaluate_applicability(
        frr_meta, platforms={"frr"}, platform_versions={"frr": None}, protocol_domains={"ospf"}
    )
    assert status_unk == "PLATFORM_MATCH_VERSION_UNKNOWN"
    assert verified_unk is False

    # Platform match, version mismatch
    status_mis, verified_mis = evaluate_applicability(
        frr_meta, platforms={"frr"}, platform_versions={"frr": "7.0"}, protocol_domains={"ospf"}
    )
    assert status_mis == "PLATFORM_MATCH_VERSION_MISMATCH"
    assert verified_mis is False

    # Platform match, version match
    status_ok, verified_ok = evaluate_applicability(
        frr_meta, platforms={"frr"}, platform_versions={"frr": "8.4"}, protocol_domains={"ospf"}
    )
    assert status_ok == "PLATFORM_MATCH_VERSION_MATCH"
    assert verified_ok is True

    # Non-existent related_capabilities never auto-registered
    resolved = resolve_related_capabilities(
        frr_meta,
        capabilities=containerlab_capabilities(),
        allowed_operations={READ_BGP_ROUTE},
    )
    assert resolved == (READ_BGP_ROUTE,)


def test_loading_security_traversal_symlink_oversize_and_undeclared_ref(tmp_path: Path) -> None:
    # Traversal in reference name
    _write_skill(tmp_path, "s1", "vendor.test", refs=("../secret",))
    with pytest.raises(SkillLoadError, match="SKILL_UNDECLARED_REFERENCE"):
        SkillRegistry.from_directory(tmp_path)

    # Symlink escaping root
    sym_root = tmp_path / "sym"
    outside = tmp_path / "outside.md"
    outside.write_text(
        "---\nskill_id: x\nversion: 1\nkind: vendor\nsummary: x\n---\nhi",
        encoding="utf-8",
    )
    (sym_root / "v").mkdir(parents=True)
    (sym_root / "v" / "SKILL.md").symlink_to(outside)
    with pytest.raises(SkillLoadError, match="SKILL_SYMLINK_FORBIDDEN"):
        SkillRegistry.from_directory(sym_root)

    # Oversized file
    big_root = tmp_path / "big"
    _write_skill(big_root, "v", "vendor.big", body="x" * (MAX_SKILL_FILE_BYTES + 10))
    with pytest.raises(SkillLoadError, match="SKILL_FILE_TOO_LARGE"):
        SkillRegistry.from_directory(big_root)

    # Runtime session rejects traversal / undeclared section / platform mismatch
    state = SkillSessionState(registry=DEFAULT_SKILL_REGISTRY, platforms=frozenset({"frr"}))
    assert state.load("../../../etc/passwd").status == "NOT_FOUND"
    assert state.load("vendor.frr", "undeclared_sec").status == "SECTION_NOT_FOUND"

    ios_state = SkillSessionState(
        registry=DEFAULT_SKILL_REGISTRY, platforms=frozenset({"cisco_ios"})
    )
    assert ios_state.load("vendor.frr").status == "PLATFORM_INAPPLICABLE"


def test_skill_instructions_cannot_expand_cli_policy() -> None:
    # Even if a skill contains imperative text, CommandSafetyPolicy remains unchanged
    dec = DEFAULT_CLI_SAFETY_POLICY.admit(platform=FRR_PLATFORM, command="configure terminal")
    assert dec.admitted is False


def test_progressive_disclosure_dedup_search_and_eviction(tmp_path: Path) -> None:
    state = SkillSessionState(
        registry=DEFAULT_SKILL_REGISTRY,
        platforms=frozenset({"frr"}),
        protocol_domains=frozenset({"ospf"}),
        max_total_chars=3000,
    )
    # Stage K1: catalog has metadata only (no body)
    catalog, omitted = state.catalog()
    assert len(catalog) >= 2
    assert omitted == 0
    assert state.slices()[0] == ()

    # Stage K2 & K3: load without hypothesis, then reuse
    fb1 = state.load("diagnostic.ospf")
    assert fb1.status == "LOADED"
    fb_reuse = state.load("diagnostic.ospf")
    assert fb_reuse.status == "REUSED"
    assert state.metrics["skill_load_calls"] == 1
    assert state.metrics["skill_reused_calls"] == 1

    # Search discovers skills
    search_fb = state.search("adjacency")
    assert search_fb.status == "CATALOG_SEARCHED"
    assert any(entry.skill_id == "diagnostic.ospf" for entry in search_fb.matching_skills)

    # Multi-hypothesis sharing & LRU eviction
    state2 = SkillSessionState(
        registry=DEFAULT_SKILL_REGISTRY,
        platforms=frozenset({"frr"}),
        protocol_domains=frozenset({"ospf"}),
        max_total_chars=2600,
    )
    state2.load("diagnostic.ospf", active_hypothesis_refs=("h1", "h2"))
    # Closing h1 keeps h2 reference
    state2.update_active_hypotheses({"h2"})
    slices, _ = state2.slices()
    assert slices[0].referenced_by_hypotheses == ("h2",)

    # Loading another large slice evicts unreferenced slices or increments omitted
    state2.load("vendor.frr", "ospf")
    state2.load("diagnostic.ospf", "adjacency")
    slices_after, omitted_slices = state2.slices()
    assert omitted_slices >= 1
    assert sum(len(s.content) for s in slices_after) <= 2600


def test_catalog_discovers_all_skills_and_explicit_limit_is_searchable(tmp_path: Path) -> None:
    for i in range(8):
        _write_skill(tmp_path, str(i), f"diagnostic.test{i}", kind="diagnostic")
    registry = SkillRegistry.from_directory(tmp_path)
    state = SkillSessionState(registry=registry, protocol_domains=frozenset({"bgp"}))
    catalog, omitted = state.catalog()
    expected_ids = {f"diagnostic.test{i}" for i in range(8)}
    assert {meta.skill_id for meta in registry.all_metadata()} == expected_ids
    assert {entry.skill_id for entry in catalog} == expected_ids
    assert omitted == 0
    matches = state.search("diagnostic.test").matching_skills
    assert {entry.skill_id for entry in matches} == expected_ids
    for skill_id in expected_ids:
        assert state.search(skill_id).matching_skills[0].skill_id == skill_id
        assert registry.get(skill_id) is not None

    limited = SkillSessionState(registry=registry, max_catalog_entries=2)
    assert limited.catalog()[1] == 6
    feedback = limited.search("diagnostic.test")
    assert len(feedback.matching_skills) == 2
    assert "more specific query" in feedback.message
    assert limited.search("diagnostic.test7").matching_skills[0].skill_id == "diagnostic.test7"


def test_scoping_protocol_does_not_exclude_diagnostic_skills() -> None:
    state = SkillSessionState(
        registry=DEFAULT_SKILL_REGISTRY,
        platforms=frozenset({"frr"}),
        protocol_domains=frozenset({"bgp"}),
    )
    catalog, _ = state.catalog()
    ospf = next(entry for entry in catalog if entry.skill_id == "diagnostic.ospf")
    assert ospf.applicability_status == "PROTOCOL_UNSCOPED"
    found = state.search("diagnostic.ospf")
    assert found.matching_skills[0].applicability_status == "PROTOCOL_UNSCOPED"
    assert state.load("diagnostic.ospf").status == "LOADED"
    assert state.load("diagnostic.ospf", "adjacency").status == "LOADED"
    assert {s.section_id for s in state.slices()[0]} == {"SKILL", "adjacency"}

    other_platform = SkillSessionState(
        registry=DEFAULT_SKILL_REGISTRY, platforms=frozenset({"cisco_ios"})
    )
    frr = next(e for e in other_platform.catalog()[0] if e.skill_id == "vendor.frr")
    assert frr.applicability_status == "PLATFORM_MISMATCH"
    assert other_platform.search("vendor.frr").matching_skills[0].skill_id == "vendor.frr"
    assert other_platform.load("vendor.frr").status == "PLATFORM_INAPPLICABLE"
    assert other_platform.slices()[0] == ()


def test_shared_registry_keeps_role_sessions_and_rerequests_isolated(tmp_path: Path) -> None:
    _write_skill(tmp_path, "a", "diagnostic.a", kind="diagnostic", body="A" * 60)
    _write_skill(tmp_path, "b", "diagnostic.b", kind="diagnostic", body="B" * 60)
    registry = SkillRegistry.from_directory(tmp_path)
    diagnosis = SkillSessionState(registry=registry, max_total_chars=60, max_load_calls=2)
    scoping = SkillSessionState(registry=registry, max_total_chars=60, max_load_calls=2)
    verifier = SkillSessionState(registry=registry, max_total_chars=60, max_load_calls=2)

    loaded = diagnosis.load("diagnostic.a", active_hypothesis_refs=("diagnosis-h1",))
    assert loaded.status == "LOADED"
    original = diagnosis.slices()[0][0]
    ref = diagnosis.canonical_ref(original)
    for role in (scoping, verifier):
        assert role.registry is diagnosis.registry
        assert role.slices()[0] == ()
        assert role.knowledge_refs() == frozenset()
        assert role.take_feedback() is None
        assert role.metrics["skill_load_calls"] == 0
        entry = next(e for e in role.catalog()[0] if e.skill_id == "diagnostic.a")
        assert entry.loaded_sections == ()
        assert role.load("diagnostic.a", remaining_case_loads=0).status == "BUDGET_EXHAUSTED"
        assert role.slices()[0] == ()
        assert role.load("diagnostic.a").status == "LOADED"
        assert role.slices()[0][0].content == original.content
        assert role.slices()[0][0].referenced_by_hypotheses == ()
        assert role.metrics["skill_load_calls"] == 1

    assert diagnosis.load("diagnostic.b").status == "LOADED"
    assert [s.skill_id for s in diagnosis.slices()[0]] == ["diagnostic.b"]
    assert ref in diagnosis.knowledge_refs()
    diagnosis_entry = next(e for e in diagnosis.catalog()[0] if e.skill_id == "diagnostic.a")
    scoping_entry = next(e for e in scoping.catalog()[0] if e.skill_id == "diagnostic.a")
    assert diagnosis_entry.loaded_sections == ()
    assert scoping_entry.loaded_sections == ("SKILL",)
    restored = diagnosis.load("diagnostic.a", remaining_case_loads=0)
    assert restored.status == "REUSED"
    assert original.content in restored.message
    assert diagnosis.slices()[0][0].content == original.content
    assert diagnosis.metrics["skill_load_calls"] == 2
    assert scoping.metrics["skill_reused_calls"] == 0
    assert verifier.take_feedback().status == "LOADED"


def test_load_feedback_enables_recovery_and_cached_content_is_visible() -> None:
    state = SkillSessionState(registry=DEFAULT_SKILL_REGISTRY, max_load_calls=1)
    assert "Search" in state.load("unknown").message
    error = state.load("diagnostic.ospf", "missing")
    assert error.status == "SECTION_NOT_FOUND"
    assert "adjacency" in error.message and "omit section" in error.message
    assert state.load("diagnostic.ospf").status == "LOADED"
    content = state.slices()[0][0].content
    reused = state.load("diagnostic.ospf", remaining_case_loads=0)
    assert reused.status == "REUSED" and content in reused.message
    assert state.take_feedback() == reused
    assert state.take_feedback() == reused
    assert state.slices()[0][0].content == content
    assert state.metrics["skill_load_calls"] == 1
    replacement = state.load("diagnostic.routing")
    assert replacement.status == "BUDGET_EXHAUSTED"
    assert state.take_feedback() == replacement
    assert state.search("ospf").status == "CATALOG_SEARCHED"
    assert state.take_feedback().status == "CATALOG_SEARCHED"


def test_evicted_cached_slice_restores_with_exhausted_budget(tmp_path: Path) -> None:
    _write_skill(tmp_path, "a", "diagnostic.a", kind="diagnostic", body="a" * 60)
    _write_skill(tmp_path, "b", "diagnostic.b", kind="diagnostic", body="b" * 60)
    state = SkillSessionState(
        registry=SkillRegistry.from_directory(tmp_path), max_total_chars=60, max_load_calls=2,
    )
    assert state.load("diagnostic.a").status == "LOADED"
    original = state.slices()[0][0]
    assert state.load("diagnostic.b").status == "LOADED"
    restored = state.load("diagnostic.a", remaining_case_loads=0, active_hypothesis_refs=("h1",))
    assert restored.status == "REUSED"
    assert state.slices()[0][0].content == original.content
    assert state.slices()[0][0].referenced_by_hypotheses == ("h1",)
    assert state.metrics["skill_load_calls"] == 2
    assert original.content in restored.message
    assert state.take_feedback() == restored
    assert state.take_feedback() == restored


def test_evicted_cached_projection_keeps_identity_when_skill_budget_changes(tmp_path: Path) -> None:
    _write_skill(tmp_path, "a", "diagnostic.a", kind="diagnostic", refs=("part",), body="a" * 60)
    ref = tmp_path / "a" / "references"
    ref.mkdir()
    (ref / "part.md").write_text("---\n---\n" + "p" * 50, encoding="utf-8")
    _write_skill(tmp_path, "b", "diagnostic.b", kind="diagnostic", body="b" * 60)
    state = SkillSessionState(
        registry=SkillRegistry.from_directory(tmp_path), max_skill_chars=80, max_total_chars=80,
    )
    assert state.load("diagnostic.a").status == "LOADED"
    original = state.slices()[0][0]
    assert state.load("diagnostic.b").status == "LOADED"
    assert state.load("diagnostic.a", "part").status == "LOADED"
    assert state.load("diagnostic.a").status == "REUSED"
    slices, _ = state.slices()
    assert [(s.section_id, s.content) for s in slices] == [("SKILL", original.content)]
    assert state.historical_slices()[0].content == original.content


@pytest.mark.asyncio
async def test_reused_feedback_reaches_actual_diagnosis_model_input() -> None:
    from anthill.contracts.diagnosis import SkillLoadProposal
    from anthill.diagnosis.agents.exceptions import ModelCallFailed
    from anthill.diagnosis.general_diagnosis.supervisor import (
        AbstainAction,
        DiagnosisProposal,
        GeneralDiagnosisAgent,
        LoadSkillDiagnosisAction,
        ReviseScopeAction,
    )

    state = SkillSessionState(registry=DEFAULT_SKILL_REGISTRY, max_load_calls=1)
    assert state.load("diagnostic.ospf").status == "LOADED"
    content = state.slices()[0][0].content
    payloads = []

    from types import SimpleNamespace

    class ProjectedPack:
        investigation_scope = SimpleNamespace(scope_id="scope:fixture", revision=0)
        case_id = "case:test"
        available_capabilities = ()

        def __init__(self) -> None:
            self.feedback = state.take_feedback()

        def model_dump(self, **kwargs):
            # Simulate a projection that drops the knowledge-slices field.
            return {"skill_feedback": self.feedback.model_dump(mode="json")}

    class Model:
        async def propose(self, role, instructions, payload, schema):
            payloads.append(payload)
            if len(payloads) == 2:
                raise ModelCallFailed("INVALID_MODEL_OUTPUT: retry")
            if len(payloads) in (1, 4):
                return DiagnosisProposal(action=LoadSkillDiagnosisAction(
                    request=SkillLoadProposal(skill_id="diagnostic.ospf", purpose="Reacquire"),
                ))
            if len(payloads) == 3:
                return DiagnosisProposal(action=ReviseScopeAction.model_validate({
                    "proposed_targets": [{"device": "router-1"}],
                    "rationale": "Continue",
                }))
            return DiagnosisProposal(action=AbstainAction(reason="Done"))

    async def revise(action):
        return "Scope revised"

    result = await GeneralDiagnosisAgent(Model(), max_turns=6).run(
        context_pack=ProjectedPack,
        revise_scope=revise,
        review_turn=lambda *_: None,
        required_stop=lambda: None,
        load_skill=lambda proposal: state.load(proposal.skill_id, remaining_case_loads=0),
    )
    assert result.code == "ABSTAIN"
    for payload in payloads[1:]:
        assert content in payload["context_pack"]["skill_feedback"]["message"]
    assert state.metrics["skill_load_calls"] == 1


def test_total_budget_applies_even_to_a_single_slice() -> None:
    state = SkillSessionState(registry=DEFAULT_SKILL_REGISTRY, max_total_chars=40)
    assert state.load("diagnostic.ospf").status == "LOADED"
    slices, _ = state.slices()
    assert len(slices[0].content) == 40
    assert slices[0].truncated


def test_builtin_skills_are_mechanism_knowledge_not_case_recipes() -> None:
    forbidden = (
        "POLICY_EVALUATES_TO",
        "RELATION_EXISTS",
        "expected_action",
        "finding_refs",
        "CONCLUDE",
        "ABSTAIN",
        "critical_unknowns",
        "question_dispositions",
        "FROM-ISP",
        "Core_SW",
    )
    for meta in DEFAULT_SKILL_REGISTRY.all_metadata():
        document = DEFAULT_SKILL_REGISTRY.get(meta.skill_id)
        assert document is not None
        bodies = [document.body, *(body for _, _, body in document.reference_bodies.values())]
        for body in bodies:
            for phrase in forbidden:
                assert phrase not in body
