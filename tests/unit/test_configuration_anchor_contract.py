"""R5b grammar, binder/schema parity, and source-coverage negative controls."""

from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from anthill.case.orchestration.decision_admission import bind_missing_entry
from anthill.case.references import ReferenceIssue
from anthill.contracts.diagnosis import ResponseAnchor
from anthill.contracts.enums import ObservationStatus
from anthill.contracts.observations import RawOutputRef
from anthill.diagnosis.general_diagnosis.native_tools import (
    bind_diagnosis_action,
    diagnosis_native_tools,
)
from anthill.network.config_scope import configuration_coverage

MISSING = {
    "device": "EDGE",
    "kind": "CONFIGURATION",
    "fault_kind": "MISSING",
    "object": "global",
    "entry": None,
    "evidence": "span:config",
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
    [tool] = [
        row["function"]
        for row in diagnosis_native_tools(
            {
                "context_pack": {"diagnosis_goal": {"symptoms": [{"symptom_id": "symptom-1"}]}},
            }
        )
        if row["function"]["name"] == "respond"
    ]
    use = {
        "decision": "complete",
        "summary": "Controlled example.",
        "selected": [{"hypothesis": "hyp:edge@1", "reports": [], "anchor": MISSING | change}],
        "basis": ["span:config"],
        "explained_symptoms": ["The control failed."],
    }
    assert schema_library.Draft202012Validator(tool["parameters"]).is_valid(use) is accepted
    if accepted:
        assert bind_diagnosis_action("respond", use).selected[
            0
        ].anchor == ResponseAnchor.model_validate(
            MISSING | change,
        )
    else:
        with pytest.raises(Exception) as error:
            bind_diagnosis_action("respond", use)
        assert error.value.code == "INVALID_TOOL_ARGUMENTS"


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
            configuration_coverage(data, scope, ("vrp" if b"return" in data else "frr", None, False))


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
    binding = SimpleNamespace(
        span=SimpleNamespace(
            stream="stdout", end_byte=len(data) - (control == "partial-delivery"), start_byte=0
        ),
        citation_receipt_ids=() if control == "no-receipt" else ("receipt",),
    )
    read = Mock(side_effect=AssertionError("must not read even local unqualified bytes"))
    context = SimpleNamespace(
        epochs=SimpleNamespace(config_epoch="now"), access=None, store=SimpleNamespace(read_raw_output=read)
    )
    with pytest.raises(ReferenceIssue) as error:
        bind_missing_entry(
            context, ResponseAnchor.model_validate(MISSING), binding, observation, "anchor"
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
