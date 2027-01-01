"""A confirmed write can select a specific version for handoff only."""

from functools import partial
from types import SimpleNamespace

from anthill.host import policy
from anthill.host.harness import _written_rows
from anthill.host.history import GENERAL, SCOPING, material_delivered


def test_own_write_is_versioned_and_handoff_only():
    rows = {
        "topology:node:A": {"id": "A", "type": "device"},
        "topology:edge:e1": {"id": "e1", "source": "A", "target": "B"},
    }
    pool = SimpleNamespace(citation_basis=lambda: rows)
    basis = {}
    tx = SimpleNamespace(
        instances=lambda case: {
            "A1": {"turn": "T1", "capability": SCOPING},
            "A2": {"turn": "T2", "capability": GENERAL},
        },
        turn_basis=lambda case, turn: basis if turn == "T1" else {},
        topology=lambda case: pool,
        diagnosis_events=lambda case: [],
        confirmed=lambda case, actor: [],
        saved_result=lambda case, ref: None,
    )
    event = dict(outcome="EXECUTED", feedback=dict(status="PARTIAL", nodes=["A"], relations=[]))
    pins = _written_rows(tx, "case", event)
    assert len(pins) == 1
    assert _written_rows(tx, "case", {**event, "outcome": "REJECTED"}) is None
    resolve = partial(policy.resolve, snapshot=lambda tx, case: (None, pool, None), material=None)
    grant = partial(
        policy.authorize,
        read_access=None,
        registered=(),
        allow_model_raw_output=True,
        store=None,
        command_catalog=None,
        read_gateway=None,
        material=None,
        resolve=resolve,
    )

    def select(actor="A1"):
        return policy.handoff_pins(tx, "case", actor, GENERAL, ["A", "e1"], grant)

    assert not select()[0]  # before the write result has reached the SDK
    basis["handoff_pins"] = list(pins)
    accepted, excluded = select()
    assert accepted == list(pins)
    assert [item["invalid_refs"] for item in excluded] == [["e1"]]
    assert not material_delivered(tx, "case", "A1")
    assert not grant(tx, "case", "A1", "disclose", (GENERAL, accepted[0]))
    assert not select("A2")[0]
    rows["topology:node:A"] = {"id": "A", "type": "device", "properties": {"changed": True}}
    assert not select()[0]
    assert select()[1][0]["code"] == "STALE_OR_DISCLOSURE_DENIED"
    del rows["topology:node:A"]
    assert not select()[0]
