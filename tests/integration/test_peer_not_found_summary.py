import json

import pytest
from gda_fixtures import validate_scripted_turn
from test_diagnose_entry import scenario, write_dotenv

from anthill.case.application import DEFAULT_QUOTAS, VerificationCaseApplication
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.context_pack import ContextPack
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.network.containerlab import Capture, DockerExecTransport
from anthill.network.environment import LabEnvironment


@pytest.mark.parametrize("mode", [
    "complete", "empty", "failed", "partial", "unknown", "badjson", "other",
    "budget", "denied", "ipv6",
])
async def test_missing_peer_summary_is_authorized_budgeted_and_returned(
    tmp_path, monkeypatch, fake_docker, mode,
):
    fake_docker.configure(scenario(present=False))
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    calls = []
    vrf, afi, peer, prefix = (
        ("blue", "ipv6", "2001:db8::99", "2001:db8:10::/64")
        if mode == "ipv6" else ("default", "ipv4", "192.0.2.99", "10.10.10.0/24")
    )
    if mode == "denied":
        from anthill.case.policies.permissions import ReadPermissionPolicy
        from anthill.contracts.errors import PermissionDenied
        check = ReadPermissionPolicy.check

        def deny_summary(self, task, request):
            if request.operation == "READ_BGP_PEER_STATUS":
                raise PermissionDenied("summary denied")
            return check(self, task, request)

        monkeypatch.setattr(ReadPermissionPolicy, "check", deny_summary)

    async def capture(_transport, _container, argv):
        command = argv[-1]
        calls.append(command)
        if "summary json" not in command:
            warning = (b'{"warning":"Other device error"}' if mode == "other" else
                       b'{"warning":"No such neighbor in this view/vrf"}')
            return Capture(stdout=warning, stderr=b"", exit_code=0, status="SUCCESS")
        if mode == "failed":
            return Capture(stdout=b"", stderr=b"failed", exit_code=1, status="FAILED")
        if mode == "badjson":
            return Capture(stdout=b"not json", stderr=b"", exit_code=0, status="SUCCESS")
        peers = {} if mode == "empty" else (
            {"2001:db8::2": {"remoteAs": 65001, "state": "Established"}}
            if mode == "ipv6" else {
                "192.0.2.2": {"remoteAs": 65001, "state": "Established"},
                "192.0.2.6": {"remoteAs": 65002, "state": "Active"},
            }
        )
        summary = {"vrfName": vrf, "peers": peers, "totalPeers": len(peers),
                   "displayedPeers": len(peers) + (mode == "partial")}
        if mode == "unknown":
            del summary["totalPeers"]
        return Capture(stdout=json.dumps(summary).encode(), stderr=b"", exit_code=0,
                       status="SUCCESS")

    monkeypatch.setattr(DockerExecTransport, "exec_read_only", capture)
    store = SQLiteDomainStore(tmp_path / "peers.sqlite")
    observed = []

    class Model:
        async def propose(self, role, _instructions, payload, schema):
            if role == "diagnosis.scoping":
                return validate_scripted_turn(
                    schema, payload, {"scope_prior": {"observation_targets": ["CE"]}},
                )
            context = ContextPack.model_validate(payload["context_pack"])
            turn = {"hypotheses": [], "critical_unknowns": []}
            if payload["diagnosis_revision"] == 0:
                return validate_scripted_turn(schema, payload, turn | {"action": {
                    "kind": "READ_NETWORK", "request": {
                        "device": "CE", "operation": "READ_BGP_ROUTE",
                        "scope": {"vrf": vrf, "afi_safi": afi, "table": "adj_rib_in_post_policy"},
                        "args": {"prefix": prefix, "peer": peer},
                        "purpose": "Inspect routes received from the peer.",
                    },
                }})
            observed.append(context.read_feedback)
            return validate_scripted_turn(schema, payload, turn | {"action": {
                "kind": "ABSTAIN", "reason": "The requested peer is unavailable.",
            }})

    quotas = dict(DEFAULT_QUOTAS)
    if mode == "budget":
        quotas[BudgetResource.NETWORK_READ] = 1
    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, model_factory=lambda _: Model(),
        discovery_reads=0, quotas=quotas,
    ).start(StartDiagnosisCommand(case_id="case:peer", scenario_id="peer",
                                  question="Destination 10.10.10.0/24 is unreachable from CE."))
    assert result.status == CaseStatus.ABSTAINED, result.rendered_answer
    (feedback,) = observed
    assert feedback.error_code == (
        "DEVICE_OUTPUT_UNRECOGNISED" if mode == "other" else "PEER_NOT_FOUND"
    )
    expected = {"complete": ("192.0.2.2", "192.0.2.6"), "empty": (),
                "ipv6": ("2001:db8::2",)}.get(mode)
    assert feedback.known_peer_ips == expected
    assert (feedback.known_peer_observation_id is not None) == (expected is not None)
    assert len(calls) == (1 if mode in {"budget", "denied", "other"} else 2)
    if len(calls) == 2:
        assert calls[1] == f"show bgp vrf {vrf} {afi} unicast summary json"
    with store.transaction(write=False) as tx:
        observations = tx.observations("case:peer")
        _, budget = tx.budget("case:peer", "VERIFICATION")
        assert len(observations) == len(calls)
        assert budget.used[BudgetResource.NETWORK_READ] == len(calls)
