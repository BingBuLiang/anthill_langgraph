from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest

from anthill.case.orchestration.decision_admission import bind_response_anchor
from anthill.case.references import ReferenceIssue
from anthill.contracts.diagnosis import ResponseAnchor
from anthill.contracts.enums import EvidenceOrigin
from anthill.contracts.evidence import ConfigPath, VersionAnchor

REF = "ev:fixture:opaque"
SUBJECT = "Port7"
STATEMENT = "up"
ENTRY = "description managed"


def fixture(origin=EvidenceOrigin.OBSERVED_STATE, delivered=True):
    is_config = origin is EvidenceOrigin.EXPLICIT_CONFIG
    path = (
        ConfigPath(
            blocks=("interface " + SUBJECT, ENTRY),
            section="interfaces",
            view="running",
            line_start=1,
            line_end=2,
            raw_line_start=1,
            raw_line_end=2,
        )
        if is_config
        else None
    )
    row = NS(
        evidence_id=REF,
        observation_id="obs:fixture",
        subject_key=SUBJECT,
        origin=origin,
        version=VersionAnchor(
            observed_at=datetime(2026, 1, 1, tzinfo=UTC), config_epoch="local", state_epoch="local"
        ),
        source_span=path,
        source_config_digest=None,
        fact={
            "kind": "vrp_cli_topology",
            "object": {
                "object_type": "INTERFACE",
                "identity": {"device": "device-a", "name": SUBJECT},
            },
            "attributes": {"physical_state": STATEMENT},
        },
    )
    obs = NS(
        observation_id=row.observation_id,
        device="device-a",
        operation="READ_CLI",
        payload={},
        raw_output_refs=(),
    )

    def resolve(ref, field, *, strict_epochs, require_delivery):
        assert ref == REF and strict_epochs
        if require_delivery and not delivered:
            raise ReferenceIssue("EVIDENCE", "NOT_DELIVERED", field, ref)
        return row

    return NS(
        session=NS(
            case=NS(task=NS(output_spec=None)),
            epistemic=NS(claims={}),
            committed_observations=[obs],
            resolve_general_evidence=resolve,
        )
    )


def anchor(kind="NON_CONFIGURATION", **changes):
    values = dict(
        device="device-a",
        object=SUBJECT,
        entry="physical_state=" + STATEMENT,
        evidence=REF,
        kind=kind,
    )
    values.update(changes)
    return ResponseAnchor(**values)


@pytest.mark.parametrize(
    ("configuration", "candidate", "expected"),
    [
        (False, anchor(), "accept"),
        (False, anchor("CONFIGURATION"), "CONFIGURATION_ANCHOR_WRONG_SOURCE"),
        (True, anchor("CONFIGURATION", entry=ENTRY), "accept"),
        (
            True,
            anchor("CONFIGURATION", entry=ENTRY, object="Port8"),
            "CONFIGURATION_ANCHOR_RANGE_MISMATCH",
        ),
        (
            True,
            anchor("CONFIGURATION", entry="different line"),
            "CONFIGURATION_ANCHOR_RANGE_MISMATCH",
        ),
        (True, anchor(), "CONFIGURATION_ANCHOR_WRONG_SOURCE"),
        (False, anchor(device="device-b"), "CONFIGURATION_ANCHOR_DEVICE_MISMATCH"),
        (False, anchor(evidence="topology:node:fixture"), "DIAGNOSIS_BASIS_WRONG_TYPE"),
    ],
)
def test_final_anchor_type(configuration, candidate, expected):
    source = EvidenceOrigin.EXPLICIT_CONFIG if configuration else EvidenceOrigin.OBSERVED_STATE
    projector = fixture(source)
    if expected == "accept":
        normalized, binding = bind_response_anchor(projector, candidate, "hyp:fixture", "anchor")
        assert binding.anchor_object == SUBJECT and normalized.evidence_ref == REF
    else:
        with pytest.raises(ReferenceIssue) as e:
            bind_response_anchor(projector, candidate, "hyp:fixture", "anchor")
        assert e.value.code == expected


def test_catalog_entry_alone_is_not_an_anchor():
    with pytest.raises(ReferenceIssue) as e:
        bind_response_anchor(fixture(delivered=False), anchor(), "hyp:fixture", "anchor")
    assert e.value.code == "EVIDENCE_NOT_DELIVERED"


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"object": "Port8"}, "STATE_ANCHOR_OBJECT_MISMATCH"),
        ({"entry": "physical_state=down"}, "STATE_ANCHOR_ENTRY_MISMATCH"),
        ({"fault_port": "Port8"}, "STATE_ANCHOR_LOCATOR_MISMATCH"),
        ({"entry": "up"}, "STATE_ANCHOR_ENTRY_MISMATCH"),
        ({"entry": "protocol_state=up"}, "STATE_ANCHOR_ENTRY_MISMATCH"),
        ({"entry": "unverified_field=up"}, "STATE_ANCHOR_ENTRY_MISMATCH"),
    ],
)
def test_state_anchor_must_match_structured_observation(change, code):
    with pytest.raises(ReferenceIssue) as e:
        bind_response_anchor(fixture(), anchor(**change), "hyp:fixture", "anchor")
    assert e.value.code == code
