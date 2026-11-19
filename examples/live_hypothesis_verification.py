"""Verify a recorded Diagnosis hypothesis on an already deployed FRR lab."""
import argparse
import asyncio
from dataclasses import asdict, replace
import json
from pathlib import Path
from uuid import uuid4

from anthill.composition import build_hypothesis_verifier, build_initialization_service, build_reasoning_store
from anthill.diagnosis.initialization.validator import ExecutionPolicy
from anthill.diagnosis.verification.gateway import LIVE_REVISION
from anthill.diagnosis.verification.models import Action, VerificationTask
from anthill.network_gateway import GatewayReadSession, NetworkToolGateway
from anthill.network_gateway.access import TestOnlyAuthorization, TestOnlyGrant
from anthill.network_gateway.containerlab import ContainerExecTransport, ContainerlabPlatformAdapter
from anthill.network_gateway.ledger import EvidenceLedger
from anthill.runtime.diagnosis import execute_diagnosis

DEVICES = frozenset({"R1", "R2", "R3"})
PREFIX = "10.10.1.0/24"
HYPOTHESES = {
    "H-advertisement-absence": f"R1 failed to originate {PREFIX} in BGP.",
    "H-export-suppression": (
        f"R3 has no selected BGP route for {PREFIX} in the default IPv4 unicast Loc-RIB. "
        "Suspected cause: R2's BGP export policy blocks the prefix toward R3."
    ),
    "H-import-rejection": f"R3 rejects {PREFIX} at import from R2.",
    "H-selection-not-installed": (
        f"R3 learned {PREFIX} as a BGP candidate, but no BGP route was installed in the FIB "
        "because of next-hop resolution or route selection."
    ),
    "H-forwarding-drop": f"A forwarding-plane drop on R3 causes traffic to {PREFIX} to fail.",
    "H-exact-route-present": f"R3 has a selected BGP route for {PREFIX} in the default IPv4 unicast Loc-RIB.",
}


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lab", required=True, help="Trusted name of the deployed Containerlab topology")
    parser.add_argument("--docker-ssh", help="SSH alias for remote Docker (default: local /var/run/docker.sock)")
    parser.add_argument("--hypothesis", default="H-export-suppression", help="Key in the Diagnosis report")
    parser.add_argument("--diagnosis-report", type=Path, help="Recorded raw General Diagnosis report JSON")
    parser.add_argument("--limited", action="store_true", help="Grant only BGP route and peer reads")
    parser.add_argument("--output", type=Path, default=Path(".anthill/live-verification"))
    args = parser.parse_args()
    platform = ContainerlabPlatformAdapter(args.lab, DEVICES)
    transport = ContainerExecTransport(docker_ssh=args.docker_ssh)
    await platform.require_running_frr(transport, "R3")

    diagnosis = json.loads(args.diagnosis_report.read_text()) if args.diagnosis_report else {
        "steps": [{
            "activity": "HYPOTHESIZE", "summary": "Record the Golden Lab candidate hypotheses.",
            "claims": [{"key": key, "kind": "HYPOTHESIS", "proposition": proposition}
                       for key, proposition in HYPOTHESES.items()],
            "assessments": [], "edges": [],
        }],
        "outcome": "PARTIAL", "summary": "Candidate hypotheses are open for verification.",
    }
    run_dir = args.output / uuid4().hex
    run_dir.mkdir(parents=True, mode=0o700)
    db = run_dir / "reasoning.sqlite3"
    service = build_initialization_service(
        db_path=db, execution_policy=ExecutionPolicy(
            max_initial_diagnosis_agents=1, observation_scope=tuple(sorted(DEVICES)),
        ),
    )
    result = await asyncio.to_thread(service.initialize, {
        "scenario_id": str(uuid4()),
        "task": {"id": 1, "question": f"Investigate propagation and installation of {PREFIX} on R3."},
    })
    if len(result.agents) != 1:
        raise RuntimeError(result.error or result.clarification_reason or "Expected one scoped diagnosis task")
    initialized, = result.agents
    store = build_reasoning_store(db_path=db)
    ledger_path = run_dir / "evidence.sqlite3"
    grant = TestOnlyGrant(
        initialized.case_id, str(initialized.root_task_id), "verification-subagent",
        "TEST_ONLY:live-verification", DEVICES, 5,
    )
    if args.limited:
        grant = replace(grant, allowed_operations=frozenset({"network.get_bgp_route", "network.get_bgp_peer_status"}))
    auth = TestOnlyAuthorization(grant)
    gateway = NetworkToolGateway(platform, transport, EvidenceLedger(ledger_path, grant.case_ref), auth)
    verifier = build_hypothesis_verifier(
        backend="openai", read_session=GatewayReadSession(gateway, auth.context), allowed_probe_entities=DEVICES,
    )

    class Runner:
        async def run(self, parent, observer):
            observer.submit(diagnosis)
            claim = observer.snapshot().claims[observer.claim_id(args.hypothesis)]
            task = VerificationTask(
                str(uuid4()), parent.case_id, str(parent.root_task_id), parent.agent_run_id,
                claim.claim_id, claim.source_event_id, "live.v1", DEVICES, LIVE_REVISION,
                frozenset({Action.READ_NETWORK_OBSERVATION}), allow_active_probe=True,
                max_tool_calls=grant.call_quota, max_steps=10, timeout_seconds=30,
            )
            self.report = await verifier.verify(parent, observer, task)
            verifier.apply_report(observer, self.report)
            return {"steps": [], "outcome": "PARTIAL", "summary": "Scoped verification report persisted."}

    runner = Runner()
    execution = await execute_diagnosis(initialized, runner, reasoning_store=store)
    state = store.load(execution.trace_id)
    report = runner.report
    persisted, = verifier.reports(state)
    if persisted != json.loads(json.dumps(asdict(report))):
        raise RuntimeError("Verification report differs after SQLite replay")
    print(json.dumps({
        "hypothesis_key": args.hypothesis,
        "claim_status": state.claims[report.hypothesis_id].status,
        "case_id": state.scope.case_id, "trace_id": execution.trace_id,
        "network_environment": {"docker_endpoint": transport.endpoint, "lab": platform.lab_name},
        "reasoning_db": str(db.resolve()), "evidence_db": str(ledger_path.resolve()),
        "report": persisted,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
