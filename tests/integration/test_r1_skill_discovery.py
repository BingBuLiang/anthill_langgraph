"""Exercise discovery and recipient-specific sharing on the actual SDK wire."""

import test_p3_s5_verification as s5_support
from test_p3_s5_verification import events, sdk_role, working_windows

from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY, SkillSessionState

s5 = s5_support.s5


def test_q37_catalog_search_ranks_relevant_skill_and_reuses_zero_match():
    state = SkillSessionState(DEFAULT_SKILL_REGISTRY)
    skill_id = "diagnostic.l3_reachability"
    for query in ("l3 reachability route lookup path coverage",
                  "L3 reachability covering route hop lookup path coverage"):
        feedback = state.search(query)
        assert feedback.matching_skills[0].skill_id == skill_id
        assert state.search("  " + query.upper() + "  ").reused_result
    assert state.load(skill_id).status == "LOADED"
    assert state.load(skill_id).status == "REUSED"
    missing = state.search("purple jaguar cello")
    assert missing.status == "CATALOG_SEARCHED"
    assert not missing.matching_skills and not missing.suggested_skills
    assert state.search("PURPLE JAGUAR CELLO").reused_result
    state.protocol_domains = frozenset({"ospf"})
    assert not state.search("purple jaguar cello").reused_result
    near = state.search("reachability cello jaguar")
    assert not near.matching_skills
    assert near.suggested_skills[0].skill_id == skill_id
    assert "skill_id" in near.message


async def test_applicable_slices_cross_roles_once_and_empty_search_is_not_progress(s5, tmp_path, monkeypatch):
    applicable = "diagnostic.ospf"
    inapplicable = "diagnostic.vrrp"
    original = s5.S5Stage.controlled_actions

    def actions(stage, role, payload, tools):
        if role.startswith("# Scoping Agent") and stage.roles["scoping"] in (1, 2):
            skill_id = applicable if stage.roles["scoping"] == 1 else inapplicable
            stage.roles["scoping"] += 1
            return [("learn", {"skill_id": skill_id})]
        return original(stage, role, payload, tools)

    monkeypatch.setattr(s5.S5Stage, "controlled_actions", actions)
    directory = tmp_path / "shared"

    def hva(turn, payload, _):
        if turn <= 2:
            return [("learn", {"query": "purple jaguar cello"})]
        [window] = working_windows(payload, s5.INITIAL_COMMAND)
        return [("report", {"status": "SUPPORTED", "rationale": "Local peer state was shown.",
                            "basis_refs": [window["evidence_ref"]]})]

    result, _ = await s5.run(s5.synthetic_fixture("atomic"), directory, offline_hva=hva)

    def bodies(title, key):
        return [[(item["skill_id"], item["section_id"], item["skill_version"], item["content"])
                 for item in payload.get(key, {}).get("knowledge_slices", [])]
                for _, payload in sdk_role(directory, title)]

    scoping = bodies("# Scoping Agent", "context_pack")
    gda = bodies("# General Diagnosis Agent", "context_pack")
    verifier = bodies("# Hypothesis Verification Agent", "context")
    original_body = next(item for turn in scoping for item in turn if item[0] == applicable)
    assert any(row["skill_id"] == inapplicable for row in events(result, "skill_loaded"))
    assert all(item[0] != inapplicable for turn in scoping for item in turn)
    assert gda[0] == verifier[0] == [original_body]
    assert all(not later for later in (*gda[1:], *verifier[1:]))
    assert events(result, "diagnosis_knowledge_delivered")[0]["knowledge_refs"][0].startswith(applicable)
    searched = events(result, "skill_discovered")
    assert [row["matches"] for row in searched] == [0, 0]
    assert [row["reused_result"] for row in searched] == [False, True]
    [report] = events(result, "verification_report")
    assert report["investigation"]["repeated_actions"] == 1
    assert "consecutive_no_progress" not in report["investigation"]
    assert not events(result, "verification_read")
