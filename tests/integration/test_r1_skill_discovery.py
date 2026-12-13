"""Skill discovery, applicability and recipient isolation on the production SDK wire."""

from collections import Counter

from test_p30_nested_resource_budget import SCOPE, ReadEnvironment, delegate
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY, SkillSessionState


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


async def test_per_actor_search_reuse_and_skill_loads_do_not_become_evidence(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "catalog.db")
    environment = ReadEnvironment()
    seen = Counter()
    scoped = {}
    canonical = "diagnostic.ospf"
    other = "diagnostic.vrrp"

    def load(sid):
        return "load_skill", {"skill_id": sid}

    def search(query):
        return "load_skill", {"query": query}

    def check_loaded(result):
        [slice] = result["knowledge_slices"]
        assert result["status"] == "LOADED"
        assert slice["skill_id"] == canonical
        assert slice["applicability_status"] == "PLATFORM_AGNOSTIC"
        identity = (slice["skill_version"], slice["content_digest"], slice["source_ref"])
        if scoped:
            assert identity == scoped["slice"]
        else:
            scoped["slice"] = identity

    def respond(ctx):
        capability = ctx["capability"]
        seen[capability] += 1
        turn = seen[capability]
        pack = ctx["workbench"]
        feedback = pack["feedback"]
        if capability == SCOPE:
            if turn == 1:
                return [load(canonical)]
            if turn == 2:
                check_loaded(feedback[0]["result"])
                return [load(other)]
            if turn == 3:
                assert feedback[0]["result"]["applicability_status"] == "PROTOCOL_UNSCOPED"
                assert not pack["evidence_summary"] and not pack["material_refs"]
                return [search("purple jaguar cello")]
            assert feedback[0]["result"]["reused_result"] is False
            return [("handoff", {"receiver": GDA, "content": "Local state still needs checking."}), WAIT]
        if capability == GDA:
            if turn == 1:
                assert not feedback and not pack["material_refs"]
                return [load(canonical)]
            if turn == 2:
                check_loaded(feedback[0]["result"])
                return [delegate(HVA, "Review guidance, not an evaluation."), WAIT]
            return [WAIT]
        if turn == 1:
            assert not feedback and not pack["material_refs"]
            return [load(canonical)]
        if turn == 2:
            check_loaded(feedback[0]["result"])
            return [search("purple jaguar cello")]
        if turn == 3:
            assert not feedback[0]["result"]["matching_skills"]
            assert feedback[0]["result"]["reused_result"] is False
            return [search("  PURPLE JAGUAR CELLO  ")]
        assert not feedback[0]["result"]["matching_skills"]
        assert feedback[0]["result"]["reused_result"] is True
        assert "_skill_search" not in feedback[0]["result"]
        return [("report", {"request_id": ctx["inbound"][0], "content": "Guidance review found no matching catalog entry."}), WAIT]

    await diagnose(
        store, monkeypatch, respond, root=SCOPE, environment=environment,
        question="OSPF service is unreachable from EXAMPLE.",
    )
    assert not environment.backend.calls
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        logs = tx.diagnosis_events(CASE)
        assert len({e["actor"] for e in logs if e["kind"] == "skill_loaded"
                    and e["skill_id"] == canonical}) == 3
        assert not tx.observations(CASE) and not tx.evidence(CASE)
        assert not any(e["kind"] in {"cognition_committed", "independent_evaluation"} for e in logs)
