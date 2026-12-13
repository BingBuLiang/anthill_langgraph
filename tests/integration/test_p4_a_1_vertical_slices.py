"""Production vertical slices for direct Evidence-based diagnosis."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from native_tool_fixture import native_call, native_payload, report_material

from gda_fixtures import material_index

from anthill.workbench.projection import material_ranges
from anthill.host.scoping_budget import ScopingLimits
from anthill.case.application import VerificationCaseApplication
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.case.commands import StartDiagnosisCommand
from anthill.case.records import CaseStatus
from anthill.host.resources import BudgetResource
from anthill.network.reads import READ_CLI
from anthill.network.capabilities import READ_BGP_ROUTE
from anthill.network.environment import LabEnvironment

LAB = "p4a1-slice"
ENDPOINT = "unix:///var/run/docker.sock"
CONTAINER_ID = "e" * 64
CE_IF_OUT = json.dumps(
    {"interfaces": {"eth0": {"ospfEnabled": True, "mtu": 1500, "area": "0.0.0.0"}}}
)
BGP_ROUTE_OUT = json.dumps({
    "vrfId": 0, "vrfName": "default", "routes": {"10.10.10.0/24": [{
        "valid": True, "bestpath": True, "prefix": "10.10.10.0", "prefixLen": 24,
        "network": "10.10.10.0", "nexthops": [{"ip": "192.0.2.6"}],
        "peer": {"peerId": "192.0.2.6", "routerId": "192.0.2.6"},
    }]},
})


IMPORT_CONFIG = (
    "router bgp 65000\n neighbor 192.0.2.6 route-map IMPORT in\n"
    "route-map IMPORT deny 10\n match ip address prefix-list BLOCKED\n"
    "ip prefix-list BLOCKED permit 10.10.10.0/24\n"
)


def _fake_docker(tmp_path: Path, *, config=IMPORT_CONFIG, bgp_summary=None, bgp_peer=None,
                 peer_view=None, peer_stderr="", bgp_route=BGP_ROUTE_OUT) -> Path:
    script = tmp_path / "fake_docker_p4a1.py"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"CE_IF = {CE_IF_OUT!r}\n"
        f"BGP_ROUTE = {bgp_route!r}\n"
        f"CONFIG = {config!r}\n"
        f"BGP_SUMMARY = {bgp_summary!r}\n"
        f"BGP_PEER = {bgp_peer!r}\n"
        f"PEER_VIEW = {peer_view!r}\n"
        f"PEER_STDERR = {peer_stderr!r}\n"
        "args = sys.argv[1:]\n"
        "if '--host' in args:\n"
        "    idx = args.index('--host')\n"
        "    args = args[idx+2:]\n"
        "cmd = args[0]\n"
        "if cmd == 'info':\n"
        "    print(json.dumps('eng-p4a1'))\n"
        "    sys.exit(0)\n"
        "if cmd == 'ps':\n"
        "    for n in ['ce', 'isp']:\n"
        f"        print(json.dumps([f'clab-{LAB}-' + n, {LAB!r}, n]))\n"
        "    sys.exit(0)\n"
        "if cmd == 'inspect':\n"
        "    cname = args[-1]\n"
        "    node = cname.split('-')[-1]\n"
        f"    print(json.dumps([{CONTAINER_ID!r} if node == 'ce' else 'f' * 64, '/' + cname, "
        f"'frrouting/frr:8.4', 'running', {LAB!r}, node]))\n"
        "    sys.exit(0)\n"
        "if cmd == 'exec':\n"
        "    cli = args[-1]\n"
        "    if 'interface' in cli:\n"
        "        sys.stdout.write(CE_IF)\n"
        "    elif 'advertised-routes' in cli and PEER_VIEW is not None:\n"
        "        sys.stdout.buffer.write(PEER_VIEW)\n"
        "        sys.stderr.write(PEER_STDERR)\n"
        "    elif '10.10.10.0/24' in cli:\n"
        "        sys.stdout.write(BGP_ROUTE)\n"
        "    elif 'running-config' in cli:\n"
        "        sys.stdout.write(CONFIG)\n"
        "    elif 'summary' in cli and BGP_SUMMARY is not None:\n"
        "        sys.stdout.write(json.dumps(BGP_SUMMARY))\n"
        "    elif 'bgp' in cli and 'neighbors' in cli and BGP_PEER is not None:\n"
        "        sys.stdout.write(json.dumps(BGP_PEER))\n"
        "    elif 'ospf neighbor' in cli:\n"
        "        sys.stdout.write(json.dumps({'ospf': {'192.0.2.1': 'Full'}}))\n"
        "    else:\n"
        "        sys.stdout.write('{}')\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _app(tmp_path: Path, model, *, quota_overrides=None, host_policy=None, validate_conclusion=None, config=IMPORT_CONFIG):
    docker = _fake_docker(tmp_path, config=config)
    store = SQLiteDomainStore(tmp_path / "case.db")
    env = LabEnvironment(lab_name=LAB, docker_endpoint=ENDPOINT, engine_id="eng-p4a1", docker_cli=str(docker))
    app = VerificationCaseApplication(
        environment=env, domain_store=store,
        host_policy=host_policy or HostPolicy(
            readable_devices=frozenset({"CE", "ISP"}),
            allowed_operations=frozenset({READ_BGP_ROUTE, READ_CLI}),
        ),
        allow_model_raw_output=True, scoping_limits=ScopingLimits(max_calls=0, case_reserve=()),
        model_factory=lambda _trace, _roles: model,
        validate_conclusion=validate_conclusion,
        quotas={
            BudgetResource.NETWORK_READ: 6,
            BudgetResource.LLM_CALL: 16, BudgetResource.EVIDENCE_ACCESS: 8,
            BudgetResource.ARCHIVE_SCAN_BYTES: 50_000, BudgetResource.MODEL_RAW_BYTES: 50_000,
            **(quota_overrides or {}),
        },
    )
    return app, store


def inspect_stdout(observation_id, query='"'):
    return {"kind": "INSPECT_EVIDENCE", "request": {
        "operation": "search", "query": query, "stream": "stdout",
        "observation_ids": [observation_id],
    }}


class DirectRouteModel:
    """Drive the native GDA tools with a concrete direct Evidence basis."""

    supports_native_tools = True
    prefix = "10.10.10.0/24"
    route_scope = {"vrf": "default", "afi_safi": "ipv4", "table": "loc_rib"}

    def __init__(self, *, invalid=False):
        self.calls = 0
        self.invalid = invalid
        self.roles = []
        self.evidence_id = None
        self.observation_id = None

    async def propose(self, role, instructions, payload, schema):
        assert role == "diagnosis.scoping"
        self.roles.append(role)
        return schema.model_validate({"goal": {"symptoms": [{
            "symptom_id": "s1", "description": "CE has a route", "object_hints": ["CE"],
        }]}, "seed_hints": ["CE"]})

    def conclusion(self, payload, report_ref=None):
        [hypothesis] = payload["committed_hypothesis_refs"]
        # A raw capture is a locator. Adopt the excerpt actually delivered to GDA.
        span = getattr(self, "gda_span", None)
        return {
            "selected_hypotheses": [hypothesis],
            "report_refs": [report_ref] if report_ref else [],
            "anchors": [{"hypothesis_ref": hypothesis, "kind": "NON_CONFIGURATION", "device": "CE",
                         "localization": "CE route or policy entry", "evidence_ref": self.evidence_id,
                         "entry": getattr(self, "gda_anchor_line", "CE route or policy entry"),
                         "span_ref": span, "contribution": "Route observed"}],
            "causal_adequacy": {
                "rationale": "Route explains observation",
                "evidence_refs": ["ev:missing" if self.invalid else span or self.evidence_id],
            },
            "explained_symptoms": ["symptom-1"],
        }

    def general_action(self, payload):
        pack = payload["context_pack"]
        if self.calls == 1:
            return native_call("read_network", {
                "device": "CE", "operation": "READ_BGP_ROUTE", "scope": self.route_scope,
                "args": {"prefix": self.prefix}, "purpose": "Inspect CE route",
            })
        if self.calls == 2 and (materials := material_index(pack)):
            evidence = materials[0]
            self.evidence_id = evidence["evidence_id"]
            self.observation_id = evidence["ref"]
            return native_call("inspect_evidence", {"request": inspect_stdout(
                self.observation_id, self.prefix,
            )["request"]})
        if self.calls == 3:
            return native_call("propose_hypotheses", {"hypotheses": [{
                "mechanism": "The route is present", "rationale": "Check the local route",
                "fault_targets": ["CE"],
            }]})
        if self.calls == 4 and self.invalid:
            return native_call("conclude", self.conclusion(payload))
        return native_call("abstain", {"reason": "No usable basis."})

    async def propose_tools(self, role, instructions, messages, tools):
        assert role == "diagnosis.general"
        self.roles.append(role)
        self.calls += 1
        payload = native_payload(messages)
        if window := next((
            row for row in material_ranges(payload)
            if row.get("ref") == getattr(self, "observation_id", None)
            and self.prefix in row["text"] and row.get("evidence_ref")
        ), None):
            self.gda_span = window["evidence_ref"]
            self.gda_anchor_line = next(
                line.strip() for line in window["text"].splitlines() if self.prefix in line
            )
        return self.general_action(payload)


class IndependentRouteModel(DirectRouteModel):
    report_ref = None
    checked = False

    async def propose_tools(self, role, instructions, messages, tools):
        if role != "diagnosis.verifier":
            return await super().propose_tools(role, instructions, messages, tools)
        self.roles.append(role)
        payload = native_payload(messages)
        if not self.checked:
            self.checked = True
            return native_call("inspect_evidence", {"request": inspect_stdout(
                self.observation_id, self.prefix,
            )["request"]})
        return native_call("report", {
            "status": "SUPPORTED", "basis_refs": [report_material(payload, self.prefix)],
            "rationale": "The assigned route is present in the delivered output.",
        })

    def general_action(self, payload):
        if self.calls <= 3:
            return super().general_action(payload)
        [hypothesis] = payload["committed_hypothesis_refs"]
        if self.calls == 4:
            return native_call("verify_open", {
                "goal": {"mode": "full_mechanism", "hypothesis": hypothesis,
                         "investigation_focus": "Is the local route present?"},
                "targets": [{"device": "CE", **self.route_scope, "prefix": self.prefix}, {"device": "CE"}],
            })
        if self.calls == 5:
            report = payload["feedback"]
            assert report["status"] == "SUPPORTED"
            self.report_ref = report["report_ref"]
            return native_call("revise_hypothesis", {
                "ref": hypothesis, "status": "SUPPORTED", "report_refs": [self.report_ref],
            })
        return native_call("conclude", self.conclusion(payload, self.report_ref))


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [False, True])
async def test_direct_evidence_decision_and_invalid_basis(tmp_path, invalid):
    model = DirectRouteModel(invalid=True) if invalid else IndependentRouteModel()
    app, _ = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id="case:p4a1", scenario_id="scen:p4a1", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert ("diagnosis.verifier" in model.roles) is not invalid
    if invalid:
        assert result.status is CaseStatus.ABSTAINED
        assert result.diagnosis_result.diagnostic_decision == "abstain"
        assert any("EVIDENCE_NOT_FOUND" in str(row["payload"]) for row in result.diagnosis_trace
                   if row["kind"] == "diagnosis_turn_rejected")
    else:
        assert result.status is CaseStatus.COMPLETED
        assert result.diagnosis_result.evidence_ids == (model.evidence_id,)
