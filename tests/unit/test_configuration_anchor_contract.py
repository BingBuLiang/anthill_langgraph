"""R5b grammar, binder/schema parity, and source-coverage negative controls."""

from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from anthill.agents.registry import AgentRoleRegistry
from anthill.evidence.epochs import ContextEpochs
from anthill.case.result_contract import ResponseAnchor
from anthill.evidence.status import ObservationStatus
from anthill.evidence.excerpts import EvidenceSpan
from anthill.evidence.observation_records import RawOutputRef
from anthill.evidence.anchors import bind_missing_entry
from anthill.evidence.references import ReferenceIssue
from anthill.host.executor import runtime_hooks
from anthill.network.capabilities import containerlab_capabilities
from anthill.network.config_scope import configuration_coverage

MISSING = {
    "device": "EDGE",
    "kind": "CONFIGURATION",
    "fault_kind": "MISSING",
    "object": "global",
    "entry": None,
    "evidence": "E1",
    "expected_spec": {"match": "EXACT_ENTRY", "tokens": ["vlan", "120"]},
}


@pytest.mark.parametrize(
    ("change", "accepted"),
    (
        ({}, True),
        ({"fault_kind": "INCORRECT", "entry": "vlan 120", "expected_spec": None}, True),
        (
            {
                "kind": "NON_CONFIGURATION",
                "fault_kind": None,
                "entry": "Routing table",
                "expected_spec": None,
            },
            True,
        ),
        ({"entry": "interface Vlanif120"}, False),
        ({"fault_kind": "EXTRANEOUS", "entry": None, "expected_spec": None}, False),
        ({"kind": "NON_CONFIGURATION"}, False),
        ({"kind": "NON_CONFIGURATION", "fault_kind": None, "entry": "Routing table"}, False),
        (
            {
                "kind": "NON_CONFIGURATION",
                "fault_kind": None,
                "entry": "Routing table",
                "expected_spec": None,
                "scope_range": [0, 100],
            },
            False,
        ),
        (
            {
                "kind": "NON_CONFIGURATION",
                "fault_kind": None,
                "entry": "Routing table",
                "expected_spec": None,
                "verified_absence": True,
            },
            False,
        ),
        ({"fault_kind": None}, False),
        ({"expected_spec": {"match": "EXACT_ENTRY", "tokens": []}}, False),
        ({"expected_spec": {"match": "ENTRY_PREFIX", "tokens": ["vlan", ".*"]}}, False),
        ({"expected_spec": {"match": "REGEX", "tokens": ["vlan", "120"]}}, False),
        ({"expected_spec": {"match": "EXACT_ENTRY", "tokens": ["vlan", "${TARGET}"]}}, False),
    ),
)
def test_anchor_native_schema_and_binder_agree(change, accepted):
    schema_library = pytest.importorskip("jsonschema")
    roles = AgentRoleRegistry.from_package()
    tool = runtime_hooks(
        roles=roles,
        read_gateway=None,
        capabilities=containerlab_capabilities(),
        epochs=ContextEpochs(),
    )["tools"]["propose_result"][0]["function"]
    use = {
        "kind": "CONCLUDE",
        "summary": "Controlled example.",
        "selected": [
            {"hypothesis": "hyp:edge@1", "evaluations": ["v:fixture"], "anchors": [MISSING | change]}
        ],
        "basis": ["E1"],
        "explained_symptoms": [dict(symptom="symptom-1",explanation="The control failed.",hypotheses=["hyp:edge@1"])],
    }
    assert schema_library.Draft202012Validator(tool["parameters"]).is_valid(use) is accepted
    if accepted:
        from anthill.case.decision import TERMINAL_PROPOSAL

        assert TERMINAL_PROPOSAL.validate_python(use).selected[
            0
        ].anchors[0] == ResponseAnchor.model_validate(
            MISSING | change,
        )
    else:
        from anthill.case.decision import TERMINAL_PROPOSAL

        with pytest.raises(ValidationError):
            TERMINAL_PROPOSAL.validate_python(use)


@pytest.mark.parametrize(
    ("data", "scope", "status"),
    (
        (
            b"router bgp 65000\n address-family ipv4 unicast\n  network 192.0.2.0/24\n"
            b" exit-address-family\n!\nend\n",
            "router bgp 65000 / address-family ipv4 unicast",
            None,
        ),
        (b"#\nreturn\n", "global", "SCOPE_INCOMPLETE"),
        (b"interface eth0\n description first line \\\n continued\nend\n", "global", "UNSUPPORTED"),
        (b'interface eth0\n description "<redacted>"\n!\nend\n', "global", "SCOPE_INCOMPLETE"),
        (b"interface eth0\n ---- More ----\n!\nend\n", "global", "SCOPE_INCOMPLETE"),
        (b"interface eth0\n first\n  ambiguous\n!\nend\n", "global", "UNSUPPORTED"),
        (b"interface eth0\n shutdown\n!\nend\n", "interface eth1", "SCOPE_NOT_FOUND"),
        (b"vlan 10\nend\nvlan 20\nend\n", "global", "SCOPE_INCOMPLETE"),
    ),
)
def test_explicit_cli_view_boundaries(data, scope, status):
    if status == "UNSUPPORTED":
        view = configuration_coverage(data, scope, ("frr", None, False))
        assert view.entries is None
        assert (view.start, view.end) == (0, len(data))
    elif status is None:
        view = configuration_coverage(data, scope, ("frr", None, False))
        assert view.entries == (("network", "192.0.2.0/24"),)
        assert b"exit-address-family" not in data[view.start : view.end]
    else:
        with pytest.raises(ValueError, match=status):
            configuration_coverage(
                data, scope, ("vrp" if b"return" in data else "frr", None, False)
            )


@pytest.mark.parametrize(
    "control",
    (
        "failed",
        "truncated",
        "unknown-completeness",
        "partial-delivery",
        "no-receipt",
        "stale",
        "unknown-epoch",
    ),
)
def test_missing_guard_never_fetches_ineligible_scope(control):
    data = b"vlan 10\nend\n"
    digest = sha256(data).hexdigest()
    stdout = RawOutputRef(
        stream="stdout",
        digest=digest,
        captured_bytes=len(data),
        capture_complete=(None if control == "unknown-completeness" else control != "truncated"),
        truncated=control == "truncated",
    )
    request = SimpleNamespace(args={"section": "all"})
    observation = SimpleNamespace(
        request=request,
        matches_request=lambda req: req is request,
        operation="READ_DEVICE_CONFIG",
        payload={
            "command": "show running-config",
            "config_epoch": {"stale": "old", "unknown-epoch": None}.get(control, "now"),
        },
        status=ObservationStatus.FAILED if control == "failed" else ObservationStatus.SUCCEEDED,
        truncated=control == "truncated",
        error_code=None,
        raw_output_refs=(stdout,),
    )
    span = EvidenceSpan(
        span_id="span:one",
        observation_id="obs",
        stream="stdout",
        blob_digest=digest,
        slice_digest=digest,
        start_byte=0,
        end_byte=len(data) - (control == "partial-delivery"),
        retained_by="i:agent",
        receipt_id="receipt",
    )
    binding = SimpleNamespace(span=span)
    read = Mock(side_effect=AssertionError("must not read even local unqualified bytes"))
    with pytest.raises(ReferenceIssue) as error:
        bind_missing_entry(
            ResponseAnchor.model_validate(MISSING),
            binding,
            observation,
            "anchor",
            config_epoch="now",
            delivered_spans=() if control == "no-receipt" else (span,),
            read_capture=read,
        )
    assert error.value.code == (
        "CONFIGURATION_ANCHOR_STALE"
        if control in {"stale", "unknown-epoch"}
        else "CONFIGURATION_ANCHOR_SCOPE_INCOMPLETE"
    )
    read.assert_not_called()


def test_device_prompt_does_not_hide_a_literal_or_replace_the_terminator():
    data = b"<edge>display current-configuration\n#\nsysname edge\n#\nreturn\n<edge>"
    view = configuration_coverage(data, "global", ("vrp", None, False))
    assert view.entries == (("sysname", "edge"),)
    with pytest.raises(ValueError, match="SCOPE_INCOMPLETE"):
        configuration_coverage(data.replace(b"return\n", b""), "global", ("vrp", None, False))
