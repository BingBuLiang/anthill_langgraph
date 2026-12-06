"""Production vertical slices for direct Evidence-based diagnosis."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from gda_fixtures import validate_scripted_turn
from native_tool_fixture import ScriptedVerificationFixture

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.application import VerificationCaseApplication
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.network import READ_CLI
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
        allow_model_raw_output=True, scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=lambda _trace: model,
        validate_conclusion=validate_conclusion,
        quotas={
            BudgetResource.VERIFY_STEP: 4, BudgetResource.NETWORK_READ: 6,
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
    """Collect route Evidence and use it directly in the diagnosis decision."""

    def __init__(self, *, invalid=False):
        self.calls = 0
        self.invalid = invalid
        self.roles = []
        self.evidence_id = None

    async def propose(self, role, instructions, payload, schema):
        self.roles.append(role)
        if role == "diagnosis.scoping":
            return validate_scripted_turn(schema, payload, {"goal": {"symptoms": [{
                "symptom_id": "s1", "description": "CE has a route", "object_hints": ["CE"],
            }]}})
        assert role == "diagnosis.general"
        self.calls += 1
        if self.calls == 1:
            return schema.model_validate({"action": {"kind": "READ_NETWORK", "request": {
                "device": "CE", "operation": "READ_BGP_ROUTE",
                "scope": {"vrf": "default", "afi_safi": "ipv4", "table": "loc_rib"},
                "args": {"prefix": "10.10.10.0/24"}, "purpose": "Inspect CE route",
            }}})
        pack = payload["context_pack"]
        if self.calls > 3 or not pack.get("evidence_summary"):
            return schema.model_validate({"action": {"kind": "ABSTAIN", "reason": "No usable basis."}})
        evidence = pack["evidence_summary"][0]
        if self.calls == 2:
            return schema.model_validate({"action": inspect_stdout(evidence["observation_id"], "10.10.10.0/24")})
        self.evidence_id = evidence["evidence_id"]
        hypothesis = {
            "ref": "H", "mechanism": "The route is present", "rationale": "CE reports the route",
            "fault_targets": ["CE"],
            "supports": [{"meaning": "The observed route", "basis_ids": [self.evidence_id]}],
        }
        basis = "ev:missing" if self.invalid else self.evidence_id
        return schema.model_validate({"hypotheses": [hypothesis], "action": {
            "kind": "CONCLUDE", "selected_hypotheses": ["H"],
            "anchors": [{"hypothesis_ref": "H", "kind": "NON_CONFIGURATION", "device": "CE",
                         "localization": "CE route or policy entry", "evidence_ref": self.evidence_id,
                         "contribution": "Route observed"}],
            "causal_adequacy": {"rationale": "Route explains observation", "evidence_refs": [basis]},
            "explained_symptoms": ["s1"],
        }})


class IndependentRouteModel(ScriptedVerificationFixture, DirectRouteModel):
    claim = None

    async def propose(self, role, instructions, payload, schema):
        if role == "diagnosis.scoping" or (role == "diagnosis.general" and not self.calls):
            return await super().propose(role, instructions, payload, schema)
        if role == "diagnosis.verifier":
            self.roles.append(role)
            evidence = payload["context"]["evidence_summary"][0]
            if not self.claim:
                self.claim = "inspected"
                return schema.model_validate({"action": inspect_stdout(evidence["observation_id"], "10.10.10.0/24")})
            return schema.model_validate(
                {
                    "action": {
                        "kind": "STOP",
                        "reason": "The route was observed.",
                        "assessments": [
                            {
                                "assessment": "SUPPORTED",
                                "basis_refs": [
                                    {
                                        "source": evidence["evidence_id"],
                                        "quote": payload["evidence_working_set"][0]["text"],
                                    }
                                ],
                                "hypothesis_relations": [
                                    {
                                        "hypothesis_ref": "H",
                                        "relation": "SUPPORTS",
                                        "explanation": "Supports the assigned route hypothesis.",
                                    }
                                ],
                                "explanation": "The route is present in the delivered output.",
                            }
                        ],
                    }
                }
            )
        self.calls += 1
        pack = payload["context_pack"]
        if self.calls == 2:
            return schema.model_validate(
                {
                    "hypotheses": [
                        {
                            "ref": "H",
                            "mechanism": "The route is present",
                            "rationale": "Check the local route",
                            "fault_targets": ["CE"],
                        }
                    ],
                    "action": {
                        "kind": "VERIFY_OPEN",
                        "goal": {
                            "mode": "full_mechanism",
                            "hypothesis": "H",
                            "investigation_focus": "Is the local route present?",
                        },
                        "targets": [
                            {
                                "device": "CE",
                                "vrf": "default",
                                "afi_safi": "ipv4",
                                "table": "loc_rib",
                                "prefix": "10.10.10.0/24",
                            },
                            {"device": "CE"},
                        ],
                    },
                }
            )
        evidence = pack["evidence_summary"][0]
        self.evidence_id = evidence["evidence_id"]
        if self.calls == 3:
            report = payload["feedback"]
            self.claim = report.agent_assessment.basis_assessment_refs[0]
            assert any(node["id"] == self.claim for node in pack["reasoning_graph"]["nodes"])
            return schema.model_validate({"action": inspect_stdout(
                evidence["observation_id"], "10.10.10.0/24",
            )})
        return schema.model_validate({
            "hypotheses": [{"ref": "H", "rationale": "The scoped observation supports this hypothesis.",
                            "evidence_assessment": "SUPPORTED", "supports": [
                                {"meaning": "Route observed", "basis_ids": [self.claim]}]}],
            "action": {"kind": "CONCLUDE", "selected_hypotheses": ["H"],
                       "anchors": [{"hypothesis_ref": "H", "kind": "NON_CONFIGURATION", "device": "CE",
                                    "localization": "CE route or policy entry", "evidence_ref": evidence["evidence_id"],
                                    "contribution": "Route observed"}],
                       "causal_adequacy": {"rationale": "Route explains observation",
                                           "evidence_refs": [evidence["evidence_id"]]},
                       "explained_symptoms": ["s1"]},
        })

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
        assert result.diagnosis_result is None
        assert any("EVIDENCE_NOT_FOUND" in str(row["payload"]) for row in result.diagnosis_trace
                   if row["kind"] == "diagnosis_turn_rejected")
    else:
        assert result.status is CaseStatus.COMPLETED
        assert result.diagnosis_result.evidence_ids == (model.evidence_id,)
