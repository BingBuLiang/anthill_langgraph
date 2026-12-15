"""Skill discovery, applicability and recipient isolation on the production SDK wire."""


from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY


def test_q37_catalog_search_ranks_relevant_skill_and_has_stable_zero_match():
    state = DEFAULT_SKILL_REGISTRY
    skill_id = "diagnostic.l3_reachability"
    for query in (
        "l3 reachability route lookup path coverage",
        "L3 reachability covering route hop lookup path coverage",
    ):
        feedback = state.search(query)
        assert feedback.matching_skills[0].skill_id == skill_id
        assert state.search("  " + query.upper() + "  ") == feedback
    assert state.load(skill_id).status == "LOADED"
    assert state.load(skill_id).content
    missing = state.search("purple jaguar cello")
    assert missing.status == "CATALOG_SEARCHED"
    assert not missing.matching_skills and not missing.suggested_skills
    assert state.search("PURPLE JAGUAR CELLO") == missing
    near = state.search("reachability cello jaguar")
    assert not near.matching_skills
    assert near.suggested_skills[0].skill_id == skill_id
    assert "skill_id" in near.message
