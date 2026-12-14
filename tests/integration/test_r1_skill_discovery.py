"""Skill discovery, applicability and recipient isolation on the production SDK wire."""

from collections import Counter

from test_p30_nested_resource_budget import SCOPE, ReadEnvironment, delegate
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose, feedback_from_wire

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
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


async def test_per_actor_search_reuse_and_skill_loads_do_not_become_evidence(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "catalog.db")
    environment = ReadEnvironment()
    seen = Counter()
    submitted = []
    scoped = {}
    canonical = "diagnostic.ospf"
    other = "diagnostic.vrrp"

    def load(sid):
        return "load_skill", {"skill_id": sid}

    def search(query):
        return "load_skill", {"query": query}

    def check_loaded(result):
        assert result["status"] == "LOADED"
        assert result["skill_id"] == canonical
        assert result["applicability_status"] == "PLATFORM_AGNOSTIC"
        identity = (result["skill_version"], result["content_digest"], result["source_ref"])
        if scoped:
            assert identity == scoped["identity"]
        else:
            scoped["identity"] = identity

    def respond(ctx):
        capability = ctx["capability"]
        seen[capability] += 1
        turn = seen[capability]
        pack = ctx["workbench"]
        feedback = feedback_from_wire(ctx, submitted[-1])
        if capability == SCOPE:
            if turn == 1:
                return [load(canonical)]
            if turn == 2:
                check_loaded(feedback[0]["result"])
                return [load(other)]
            if turn == 3:
                assert feedback[0]["result"]["applicability_status"] == "PLATFORM_AGNOSTIC"
                assert not pack["evidence_summary"] and not pack["material_refs"]
                return [search("purple jaguar cello")]
            assert feedback[0]["result"]["reused_result"] is False
            return [
                ("handoff", {"receiver": GDA, "content": "Local state still needs checking."}),
                WAIT,
            ]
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
        return [
            (
                "report",
                {
                    "request_id": ctx["inbound"][0],
                    "content": "Guidance review found no matching catalog entry.",
                },
            ),
            WAIT,
        ]

    await diagnose(
        store,
        monkeypatch,
        respond,
        root=SCOPE,
        environment=environment,
        submitted=submitted,
        question="OSPF service is unreachable from EXAMPLE.",
    )
    assert not environment.backend.calls
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        logs = tx.diagnosis_events(CASE)
        assert (
            len(
                {
                    e["actor"]
                    for e in logs
                    if e.get("name") == "load_skill"
                    and e.get("result", {}).get("status") == "LOADED"
                    and e["result"]["skill_id"] == canonical
                }
            )
            == 3
        )
        assert not tx.observations(CASE) and not tx.evidence(CASE)
        assert not any(e["kind"] in {"cognition_committed", "independent_evaluation"} for e in logs)
