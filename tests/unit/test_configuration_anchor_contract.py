"""FaultLocation schema parity and configuration capture envelope controls."""

from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from anthill.agents.registry import AgentRoleRegistry
from anthill.case.decision import TERMINAL_PROPOSAL
from anthill.case.result_contract import FaultLocation
from anthill.evidence.capture import configuration_capture_complete
from anthill.evidence.coverage import complete_configuration_coverage
from anthill.evidence.epochs import ContextEpochs
from anthill.evidence.excerpts import EvidenceSpan
from anthill.evidence.observation_records import RawOutputRef
from anthill.evidence.status import ObservationStatus
from anthill.host.executor import runtime_hooks
from anthill.network.capabilities import containerlab_capabilities
from anthill.reasoning.result_proposals import SaveDiagnosis

MISSING = {"fault_kind": "MISSING", "object": "设备缺少所需策略", "references": ["span:configured"]}


@pytest.mark.parametrize(
    ("change", "accepted"),
    (
        ({}, True),
        ({"device": "EDGE"}, True),
        ({"fault_kind": "OPERATIONAL", "references": ["ev:state"]}, True),
        ({"object": "custom policy / 嵌套规则", "references": ["claim:edge@1"]}, True),
        ({"fault_kind": "INCORRECT", "references": ["E1"]}, True),
        ({"fault_kind": "EXTRANEOUS", "references": ["claim:edge@12", "span:archive"]}, True),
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
        roles=AgentRoleRegistry.from_package(), read_gateway=None, capabilities=containerlab_capabilities(),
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
    assert jsonschema.Draft202012Validator(schema).is_valid(use) is accepted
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
    "different-digest", "restricted-view",
])
def test_complete_range_verifies_a_single_observation_and_never_reads_an_ineligible_source(defect):
    data = b"vlan 10\nend\n"
    digest = sha256(data).hexdigest()
    request = SimpleNamespace(
        operation="READ_DEVICE_CONFIG", args={"section": "bgp" if defect == "restricted-view" else "all"},
    )
    raw = RawOutputRef(
        stream="stdout", digest=digest, captured_bytes=len(data),
        capture_complete=None if defect == "unknown" else defect != "truncated",
        truncated=defect == "truncated",
    )
    source = SimpleNamespace(
        observation_id="obs:current", request=request, matches_request=lambda req: req is request,
        operation="READ_DEVICE_CONFIG", payload={
            "command": "show running-config bgp" if defect == "restricted-view" else "show running-config",
            "config_epoch": "old" if defect == "stale" else "now",
        },
        status=ObservationStatus.FAILED if defect == "failure" else ObservationStatus.SUCCEEDED,
        truncated=defect == "truncated", error_code=None,
        raw_archive_status="UNAVAILABLE" if defect == "unavailable" else "AVAILABLE",
        raw_output_refs=(raw,),
    )
    def span(start, stop, oid, blob):
        return EvidenceSpan(
            span_id=f"span:{start}", observation_id=oid, stream="stdout", start_byte=start,
            end_byte=stop, blob_digest=blob, slice_digest=sha256(data[start:stop]).hexdigest(),
            retained_by="i:recipient", receipt_id="fixture-receipt",
        )
    first = span(0, 4, source.observation_id, digest)
    last = span(
        5 if defect == "gap" else 4, len(data),
        "obs:other" if defect == "different-capture" else source.observation_id,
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
