from types import SimpleNamespace as NS

import pytest

from anthill.case.orchestration.cognition import evidence_pin
from anthill.case.orchestration.report_fact_handoff import (
    project_report_facts,
    report_fact_is_current,
)
from anthill.case.references import ReferenceIssue
from anthill.contracts.enums import EvidenceOrigin
from anthill.contracts.evidence import Coverage, VersionAnchor


def record(n, kind="vrp_cli_topology", large=False):
    return NS(
        evidence_id="ev:unit:" + str(n),
        observation_id="obs:" + str(n),
        subject_key="interface",
        origin=EvidenceOrigin.OBSERVED_STATE,
        coverage=Coverage.model_construct(),
        version=VersionAnchor.model_construct(config_epoch="config", state_epoch="state"),
        parser_version="unit",
        semantic_model_version="unit",
        fact={"kind": kind, "attribute": "x" * 5000 if large else "reported state"},
    )


class Recipient:
    def __init__(self, rows, problem=None, provenance=True):
        self.rows = {r.evidence_id: r for r in rows}
        self.problem = problem
        self.access = NS(confirmed_topology_fact=lambda ref, fact: provenance)
        self.delivered_material_refs = set()

    def resolve_general_evidence(self, ref, field, *, strict_epochs, require_delivery):
        assert strict_epochs and not require_delivery
        if self.problem:
            raise ReferenceIssue("EVIDENCE", self.problem, field, ref)
        return self.rows[ref]


def report(rows, *, stale_pin=False, cited=True):
    return NS(
        basis_refs=[r.evidence_id for r in rows] if cited else [],
        material=[
            NS(ref=r.evidence_id, version="old" if stale_pin else evidence_pin(r)) for r in rows
        ],
    )


def test_projection_does_not_grant_and_revalidates_content():
    row = record(0)
    session = Recipient([row])
    original = [{"evidence_id": row.evidence_id, "fact": {}}]
    projected = project_report_facts(session, original, [report([row])])
    assert len(projected) == 1 and projected[0]["fact"] == row.fact
    assert original[0]["fact"] == {} and not session.delivered_material_refs
    assert report_fact_is_current(session, row.evidence_id, row.fact)
    assert not report_fact_is_current(session, row.evidence_id, {"kind": "vrp_cli_topology"})
    session.problem = "OUTSIDE_SCOPE"
    assert not report_fact_is_current(session, row.evidence_id, row.fact)


@pytest.mark.parametrize(
    "scenario",
    [
        "OUTSIDE_SCOPE",
        "STALE",
        "bad_version",
        "not_cited",
        "bad_archive",
        "raw_only",
        "bytes",
        "no_access",
    ],
)
def test_unavailable_facts_remain_unavailable(scenario):
    row = record(
        0, "raw_cli" if scenario == "raw_only" else "vrp_cli_topology", large=scenario == "bytes"
    )
    session = Recipient(
        [row],
        problem=scenario if scenario in {"OUTSIDE_SCOPE", "STALE"} else None,
        provenance=scenario != "bad_archive",
    )
    if scenario == "no_access":
        session.access = None
    r = report([row], stale_pin=scenario == "bad_version", cited=scenario != "not_cited")
    assert project_report_facts(session, [], [r]) == []
    assert not session.delivered_material_refs


def test_handoff_count_cap_and_no_duplicate_rows():
    rows = [record(n) for n in range(7)]
    session = Recipient(rows)
    rs = report(rows)
    result = project_report_facts(session, [], [rs, rs])
    assert len(result) == 5
    assert len({r["evidence_id"] for r in result}) == 5
