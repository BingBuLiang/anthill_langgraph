"""FaultLocation schema parity and configuration capture envelope controls."""

from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from anthill.agents.registry import AgentRoleRegistry
from anthill.case.result import FaultLocation
from anthill.evidence.capture import configuration_capture_complete
from anthill.evidence.coverage import complete_configuration_coverage
from anthill.evidence.observations import ObservationStatus, RawOutputRef, VersionAnchor
from anthill.evidence.pool import EvidenceSpan
from anthill.evidence.observations import ContextEpochs
from anthill.host.executor import runtime_hooks
from anthill.host.results import TERMINAL_PROPOSAL
from anthill.reasoning.result_proposals import SaveDiagnosis

MISSING = {"fault_kind": "MISSING", "object": "设备缺少所需策略", "references": ["E1"]}


@pytest.mark.parametrize(
    ("change", "accepted"),
    (
        ({}, True),
        ({"device": "EDGE"}, True),
        ({"fault_kind": "OPERATIONAL", "references": ["E3"]}, True),
        ({"object": "custom policy / 嵌套规则", "references": ["claim:edge@1"]}, True),
        ({"fault_kind": "INCORRECT", "references": ["E1"]}, True),
        ({"fault_kind": "EXTRANEOUS", "references": ["claim:edge@12", "E2"]}, True),
        ({"references": ["claim:edge"]}, False),
        ({"references": ["result:unknown"]}, False),
        ({"references": []}, False),
        ({"fault_kind": "CONFIGURATION"}, False),
        ({"kind": "CONFIGURATION"}, False),
        ({"entry": "interface Vlanif120"}, False),
        ({"evidence": "span:legacy"}, False),
        ({"fault_reason": "a task output belongs elsewhere"}, False),
        ({"fault_port": "edge"}, False),
        ({"scope_range": [0, 100]}, False),
        ({"expected_spec": {"match": "EXACT_ENTRY", "tokens": ["vlan", "120"]}}, False),
    ),
)
def test_native_location_schema_only_exposes_generic_fields(change, accepted):
    jsonschema = pytest.importorskip("jsonschema")
    tool = runtime_hooks(
        roles=AgentRoleRegistry.from_package(), read_gateway=None,
        epochs=ContextEpochs(),
    )["tools"]["save_diagnosis"][0]["function"]
    schema = tool["parameters"]
    location = MISSING | change
    native = dict(location)
    native["sources"] = native.pop("references")
    native["outputs"] = [{"fault_reason": "policy error", "fault_port": "P1"}]
    use = {
        "summary": "Controlled example.",
        "hypothesis": "hyp:edge@1", "reports": ["m:fixture"], "locations": [native],
        "explains": [{"symptom": "symptom-1", "reason": "The control failed."}],
    }
    assert set(schema["$defs"]["Location"]["properties"]) == {
        "device", "object", "fault_kind", "sources", "outputs",
    }
    assert not {"anchors", "output_selections"} & schema["properties"].keys()
    wire = dict(use, hypothesis="H1@1", locations=[dict(
        native, sources=[ref.replace("claim:edge", "C1") for ref in native["sources"]],
    )])
    assert jsonschema.Draft202012Validator(schema).is_valid(wire) is accepted
    if accepted:
        action = SaveDiagnosis.model_validate(use).terminal()
        assert action.locations[0] == FaultLocation.model_validate(location)
        assert action.output_selections[0].location_index == 0
    else:
        with pytest.raises(ValidationError):
            SaveDiagnosis.model_validate(use).terminal()


def test_location_object_must_not_be_blank():
    with pytest.raises(ValidationError, match="object"):
        FaultLocation.model_validate(MISSING | {"object": " \t "})


@pytest.mark.parametrize(
    ("data", "terminator", "complete"),
    [
        ("设备 policy\n\t未知内容 <示例>\nend".encode(), b"end", True),
        (b"interface eth0\n description first line \\\n continued\nend\n", b"end", True),
        (b"<edge>display current-configuration\n#\nsysname edge\n#\nreturn\n<edge>", b"return", True),
        (b"<edge>display current-configuration\n#\nsysname edge\n#\n<edge>", b"return", False),
        (b"#\nreturn\n", b"return", False),
        (b"edge# show running-config\nend\n", b"end", False),
        (b"% Invalid input detected\nend\n", b"end", False),
        (b"display current-configuration\nreturn\n", b"return", False),
        (b'interface eth0\n description "<redacted>"\n!\nend\n', b"end", False),
        (b"interface eth0\n ---- More ----\n!\nend\n", b"end", False),
        (b"vlan 10\nend\nvlan 20\nend\n", b"end", False),
        (b"interface eth0\n\t[ omitted ]\nend\n", b"end", False),
        (b"interface eth0\n\t***\nend\n", b"end", False),
        (b"interface eth0\n\tError: capture unavailable\nend\n", b"end", False),
    ],
)
def test_capture_framing_only(data, terminator, complete):
    assert configuration_capture_complete(data, terminator) is complete


@pytest.mark.parametrize("defect", [
    None, "stale", "unknown", "truncated", "unavailable", "failure", "gap", "different-capture",
    "different-version", "different-digest", "restricted-view",
])
def test_complete_range_verifies_a_single_observation_and_never_reads_an_ineligible_source(defect):
    data = b"vlan 10\nend\n"
    digest = sha256(data).hexdigest()
    request = SimpleNamespace(
        command="show running-config bgpd" if defect == "restricted-view" else "show running-config",
    )
    raw = RawOutputRef(
        stream="stdout", digest=digest, captured_bytes=len(data),
        capture_complete=None if defect == "unknown" else defect != "truncated",
        truncated=defect == "truncated",
    )
    source = SimpleNamespace(
        device="CE", version=VersionAnchor(config_epoch="now", observed_at="2026-01-01T00:00:00Z"),
        observation_id="O1", request=request, matches_request=lambda req: req is request,
        operation="READ_CLI", payload={
            "executed_command":request.command, "source":"CTBENCH_STATIC_REPLAY",
            "config_epoch": "old" if defect == "stale" else "now",
        },
        status=ObservationStatus.FAILED if defect == "failure" else ObservationStatus.SUCCEEDED,
        truncated=defect == "truncated", error_code=None,exit_code=0,
        raw_archive_status="UNAVAILABLE" if defect == "unavailable" else "AVAILABLE",
        raw_output_refs=(raw,),
    )
    def span(start, stop, oid, blob):
        version = source.version
        if start and defect == "different-version":
            version = version.model_copy(update={"state_epoch": "another"})
        return EvidenceSpan(
            device=source.device, command=request.command, origin="EXPLICIT_CONFIG",
            captured_bytes=len(data), capture_complete=raw.capture_complete, truncated=raw.truncated,
            coverage={"domain": "fixture"}, version=version, initiator=None, executor=None,
            span_id=f"E{start+1}", observation_id=oid, stream="stdout", start_byte=start,
            end_byte=stop, blob_digest=blob, slice_digest=sha256(data[start:stop]).hexdigest(),

        )
    first = span(0, 4, source.observation_id, digest)
    last = span(
        5 if defect == "gap" else 4, len(data),
        "O2" if defect == "different-capture" else source.observation_id,
        "1" * 64 if defect == "different-digest" else digest,
    )
    read_capture = Mock(return_value=data)
    assert complete_configuration_coverage(source, (first, last), "now", read_capture) == (defect is None)
    if defect is None:
        read_capture.assert_called_once_with(digest, len(data))
    else:
        read_capture.assert_not_called()


def test_score_index_is_inferred_only_for_a_single_location():
    data = {
        "kind": "CONCLUDE", "summary": "Policy absent.", "hypothesis": "hyp:edge@1",
        "locations": [MISSING], "output_selections": [{"fault_reason": "policy error"}],
        "explained_symptoms": [{"symptom": "s", "explanation": "Traffic bypassed policy."}],
    }
    assert TERMINAL_PROPOSAL.validate_python(data).output_selections[0].location_index == 0
    data["locations"].append(MISSING | {"object": "another policy"})
    with pytest.raises(ValidationError, match="location_index"):
        TERMINAL_PROPOSAL.validate_python(data)
    data["output_selections"][0]["location_index"] = 1
    assert TERMINAL_PROPOSAL.validate_python(data).output_selections[0].location_index == 1
