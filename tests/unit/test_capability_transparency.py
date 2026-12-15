from anthill.case.records import DiagnosisGoal, TaskContract
from anthill.entrypoints.presentation import render_task_initialization
from anthill.host.scopes import InvestigationScope
from anthill.topology.pool import TopologyPool

_CASE = "case:transparency"


def _peer_graph(ref):
    from anthill.topology.pool import AddEdge, UpsertNode

    graph = TopologyPool(case_id=_CASE)
    basis = dict(basis="observed", sources=[ref])
    for key in ("CE", "CE/192.0.2.2"):
        graph.apply(UpsertNode(id=key, type="endpoint", **basis))
    graph.apply(AddEdge(source="CE", relation="peer", target="CE/192.0.2.2", **basis))
    return graph


def test_only_observed_relations_are_presented():
    task = TaskContract(
        question="Check neighbors",
        goal=DiagnosisGoal.single_symptom("Adjacency lost"),
        readable_devices={"CE"},
        allowed_operations={"READ_CLI"},
    )
    scope = InvestigationScope(
        scope_id="scope", case_id=_CASE, revision=1, observation_targets={"CE"}
    )
    rendered = render_task_initialization(task=task, scope=scope, network_context=_peer_graph("E1"))
    observed = next(line for line in rendered.splitlines() if "observed relation-types:" in line)
    assert "peer" in observed and "VRRP" not in observed
    assert "observed relation-types:" not in render_task_initialization(task=task, scope=scope)
