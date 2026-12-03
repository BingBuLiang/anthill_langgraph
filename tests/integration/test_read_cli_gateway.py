"""Integration tests for READ_CLI Gateway, Transport, Observation, and EvidenceAccess."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from anthill.case.budget import BudgetLedger
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.evidence_access import EvidenceAccess
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord, DiagnosisGoal, ReportedSymptom, TaskContract
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import BudgetResource, EvidenceReadStatus, ObservationStatus
from anthill.contracts.evidence_access import (
    EvidenceAction,
    ReadEvidenceAction,
    RetainEvidenceAction,
)
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.capabilities import (
    READ_BGP_ROUTE,
    READ_DEVICE_CONFIG,
    containerlab_capabilities,
)
from anthill.network.cli_policy import DEFAULT_CLI_SAFETY_POLICY, FRR_CLI_POLICY_VERSION
from anthill.network.containerlab import (
    ContainerlabTopology,
    DockerExecTransport,
    LabConfigurationError,
    LabSnapshot,
)
from anthill.network.environment import ContainerlabSession
from anthill.network.raw_outputs import RawOutputStore

LAB = "sdo-p1-lab"
ENDPOINT = "unix:///var/run/docker.sock"
CONTAINER_ID = "c" * 64
NODES = frozenset({"CE", "ISP"})


def _fake_docker_cli(
    tmp_path: Path, *, exec_stdout: str = "", exit_code: int = 0, sleep_s: float = 0.0,
) -> tuple[Path, Path]:
    log = tmp_path / "docker_calls.jsonl"
    script = tmp_path / "fake_docker.py"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys, time\n"
        f"LOG = {str(log)!r}\n"
        f"EXEC_STDOUT = {exec_stdout!r}\n"
        f"EXIT_CODE = {exit_code!r}\n"
        f"SLEEP_S = {sleep_s!r}\n"
        "args = sys.argv[1:]\n"
        "with open(LOG, 'a') as f:\n"
        "    f.write(json.dumps(args) + '\\n')\n"
        "if '--host' in args:\n"
        "    idx = args.index('--host')\n"
        "    args = args[idx+2:]\n"
        "cmd = args[0]\n"
        "if cmd == 'inspect':\n"
        "    cname = args[-1]\n"
        "    node = cname.split('-')[-1]\n"
        f"    print(json.dumps([{CONTAINER_ID!r}, '/' + cname, "
        f"'frrouting/frr:8.4', 'running', {LAB!r}, node]))\n"
        "    sys.exit(0)\n"
        "if cmd == 'exec':\n"
        "    if SLEEP_S > 0:\n"
        "        time.sleep(SLEEP_S)\n"
        "    sys.stdout.write(EXEC_STDOUT)\n"
        "    sys.exit(EXIT_CODE)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script, log


def _make_case(
    *,
    allowed_operations: tuple[str, ...] = (READ_CLI, READ_BGP_ROUTE),
    denied_operations: tuple[str, ...] = (),
    readable_devices: tuple[str, ...] = ("CE",),
    denied_read_devices: tuple[str, ...] = (),
) -> CaseRecord:
    return CaseRecord(
        case_id="case-p1-1",
        task=TaskContract(
            question="Check OSPF neighbor on CE",
            goal=DiagnosisGoal(
                symptoms=(
                    ReportedSymptom(symptom_id="sym-1", description="OSPF adjacency down on CE"),
                )
            ),
            readable_devices=readable_devices,
            denied_read_devices=denied_read_devices,
            allowed_operations=allowed_operations,
            denied_operations=denied_operations,
        ),
    )


@pytest.mark.asyncio
async def test_read_cli_executes_without_capability_and_produces_raw_evidence(
    tmp_path: Path,
) -> None:
    ospf_out = json.dumps({"neighbors": {"10.0.0.2": [{"nbrState": "Full/DR"}]}})
    docker_cli, log = _fake_docker_cli(tmp_path, exec_stdout=ospf_out)
    store = SQLiteDomainStore(tmp_path / "domain.db")
    case = _make_case()
    with store.transaction(write=True) as tx:
        tx.create(case)
    raw_outputs = store.raw_outputs(case.case_id)
    session = ContainerlabSession(
        topology=ContainerlabTopology(LAB, NODES),
        transport=DockerExecTransport(ENDPOINT, executable=str(docker_cli)),
        snapshot=LabSnapshot(
            config_epoch="cfg:1",
            state_epoch="st:1",
        ),
        raw_outputs=raw_outputs,
    )
    obs_store = InMemoryObservationStore()
    gw = session.gateway(
        case=case,
        capabilities=containerlab_capabilities(),
        observations=obs_store,
        permissions=ReadPermissionPolicy(set(case.task.allowed_operations)),
        cli_policy=DEFAULT_CLI_SAFETY_POLICY,
    )
    req = ReadRequest(
        case_id=case.case_id,
        request_id="req-cli-1",
        device="CE",
        operation=READ_CLI,
        args={"command": "  show  ip   ospf   neighbor   json "},
    )
    obs = await gw.read(req)
    assert obs.status is ObservationStatus.SUCCEEDED
    assert obs.raw_archive_status == "AVAILABLE"
    assert len(obs.raw_output_refs) >= 1
    assert obs.normalization_status == "UNSUPPORTED"
    assert obs.normalization_error == "RAW_CLI_UNPARSED"
    assert obs.payload["executed_command"] == "show ip ospf neighbor json"
    assert obs.payload["requested_command"] == "show ip ospf neighbor json"
    assert obs.payload["platform"] == "frr"
    assert obs.payload["platform_version"] is None
    assert obs.payload["safety_policy_version"] == FRR_CLI_POLICY_VERSION
    assert obs.executor == f"containerlab:{LAB}"

    # Verify normalized command was sent to vtysh -c
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    exec_call = [c for c in calls if "exec" in c][0]
    assert exec_call[-3:] == ["vtysh", "-c", "show ip ospf neighbor json"]

    # Raw CLI evidence is available without a parser and never invents structured facts.
    assert obs.request is not None
    interpreter = ObservationInterpreter(containerlab_capabilities())
    result = interpreter.interpret_result(obs.request, obs)
    assert result.status is EvidenceReadStatus.ACQUIRED
    assert result.error_code is None
    assert len(result.records) == 1
    assert result.records[0].fact["kind"] == "raw_cli"

    forged = obs.model_copy(
        deep=True,
        update={
            "normalization_status": "READY",
            "normalization_error": None,
            "payload": {"routes": []},
        },
    )
    forged_result = interpreter.interpret_result(obs.request, forged)
    assert forged_result.status is EvidenceReadStatus.ACQUIRED
    assert forged_result.records[0].fact["kind"] == "raw_cli"

    assert len(forged_result.records) == 1
    assert "routes" not in forged_result.records[0].fact

    # Commit observation and verify EvidenceAccess works with full P0-C protections
    with store.transaction(write=True) as tx:
        tx.append_observation(obs)

    budget = BudgetLedger({
        BudgetResource.EVIDENCE_ACCESS: 10,
        BudgetResource.ARCHIVE_SCAN_BYTES: 10000,
        BudgetResource.MODEL_RAW_BYTES: 10000,
    })
    trace = DiagnosisTrace(case.case_id, store=store)
    access = EvidenceAccess(
        store=store,
        case=lambda: case,
        actor="diagnosis.general",
        allow_text=True,
        budget=budget,
        trace=trace,
        epochs=ContextEpochs(config_epoch="cfg:1", state_epoch="st:1"),
        remaining_seconds=lambda: 60.0,
        persist_budget=lambda _tx: None,
    )
    assert access.execute(
        EvidenceAction(
            ReadEvidenceAction(
                operation="read",
                observation_ids=(obs.observation_id,),
                stream="stdout",
                line=1,
            )
        )
    ) is True
    feedback = access.take_feedback()
    assert feedback is not None
    access.delivered(feedback, "diagnosis:0")
    windows = feedback["windows"]
    assert isinstance(windows, list) and isinstance(windows[0], dict)
    receipt_id = windows[0]["receipt_id"]
    assert isinstance(receipt_id, str)
    assert access.execute(
        EvidenceAction(
            RetainEvidenceAction(
                operation="retain",
                receipt_id=receipt_id,
                byte_range=(0, len(ospf_out.encode())),
            )
        )
    ) is True
    assert len(access.spans()) == 1


@pytest.mark.asyncio
async def test_business_permissions_do_not_imply_read_cli_and_denials_never_dispatch(
    tmp_path: Path,
) -> None:
    docker_cli, log = _fake_docker_cli(tmp_path, exec_stdout="{}")
    session = ContainerlabSession(
        topology=ContainerlabTopology(LAB, NODES),
        transport=DockerExecTransport(ENDPOINT, executable=str(docker_cli)),
    )
    # Task only has READ_BGP_ROUTE and READ_DEVICE_CONFIG, NOT READ_CLI
    case_no_cli = _make_case(allowed_operations=(READ_BGP_ROUTE, READ_DEVICE_CONFIG))
    gw = session.gateway(
        case=case_no_cli,
        capabilities=containerlab_capabilities(),
        observations=InMemoryObservationStore(),
        permissions=ReadPermissionPolicy(set(case_no_cli.task.allowed_operations)),
    )
    obs = await gw.read(
        ReadRequest(
            case_id=case_no_cli.case_id,
            request_id="req-no-cli",
            device="CE",
            operation=READ_CLI,
            args={"command": "show ip ospf neighbor json"},
        )
    )
    assert obs.status is ObservationStatus.UNSUPPORTED
    assert obs.executor is None
    assert not log.exists()

    # Unsafe command denied by CommandSafetyPolicy without touching Transport
    case_with_cli = _make_case(allowed_operations=(READ_CLI,))
    gw2 = session.gateway(
        case=case_with_cli,
        capabilities=containerlab_capabilities(),
        observations=InMemoryObservationStore(),
        permissions=ReadPermissionPolicy({READ_CLI}),
    )
    unsafe_obs = await gw2.read(
        ReadRequest(
            case_id=case_with_cli.case_id,
            request_id="req-unsafe",
            device="CE",
            operation=READ_CLI,
            args={"command": "configure terminal"},
        )
    )
    assert unsafe_obs.status is ObservationStatus.PERMISSION_DENIED
    assert unsafe_obs.executor is None
    assert not log.exists()

    # Unauthorized device denied without touching Transport
    unauth_obs = await gw2.read(
        ReadRequest(
            case_id=case_with_cli.case_id,
            request_id="req-unauth-dev",
            device="ISP",
            operation=READ_CLI,
            args={"command": "show ip ospf neighbor json"},
        )
    )
    assert unauth_obs.status is ObservationStatus.PERMISSION_DENIED
    assert unauth_obs.executor is None
    assert not log.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "task_sections", "policy_sections", "denied_sections", "allowed"),
    [
        ("show running-config bgpd", {"bgp"}, {"bgp"}, set(), True),
        ("show  running-config  ospfd", {"bgp"}, {"bgp", "ospf"}, set(), False),
        ("show running-config ospfd", {"ospf"}, {"bgp"}, set(), False),
        ("show running-config ospfd", {"ospf"}, {"ospf"}, set(), True),
        ("show running-config ospf6d", {"ospf6"}, {"ospf6"}, set(), True),
        ("show running-config zebra", {"zebra"}, {"zebra"}, {"zebra"}, False),
        ("show running-config", {"all"}, {"all"}, set(), False),
    ],
)
async def test_cli_config_sections_require_task_and_policy_authorization(
    tmp_path: Path, command: str, task_sections: set[str], policy_sections: set[str],
    denied_sections: set[str], allowed: bool,
) -> None:
    docker_cli, log = _fake_docker_cli(tmp_path, exec_stdout="configuration")
    session = ContainerlabSession(
        topology=ContainerlabTopology(LAB, NODES),
        transport=DockerExecTransport(ENDPOINT, executable=str(docker_cli)),
    )
    case = _make_case(allowed_operations=(READ_CLI,))
    case = case.model_copy(update={"task": case.task.model_copy(
        update={"allowed_config_sections": frozenset(task_sections)},
    )})
    gateway = session.gateway(
        case=case,
        capabilities=containerlab_capabilities(),
        observations=InMemoryObservationStore(),
        permissions=ReadPermissionPolicy(
            {READ_CLI}, allowed_config_sections=policy_sections,
            denied_config_sections=denied_sections,
        ),
    )
    obs = await gateway.read(ReadRequest(
        case_id=case.case_id, request_id="config-read", device="CE",
        operation=READ_CLI, args={"command": command},
    ))
    assert obs.status is (ObservationStatus.SUCCEEDED if allowed else ObservationStatus.PERMISSION_DENIED)
    calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    assert any("exec" in call for call in calls) is allowed


@pytest.mark.asyncio
async def test_cli_config_task_deny_prevents_dispatch(tmp_path: Path) -> None:
    docker_cli, log = _fake_docker_cli(tmp_path)
    session = ContainerlabSession(
        topology=ContainerlabTopology(LAB, NODES),
        transport=DockerExecTransport(ENDPOINT, executable=str(docker_cli)),
    )
    case = _make_case(allowed_operations=(READ_CLI,))
    case = case.model_copy(update={"task": case.task.model_copy(
        update={"denied_config_sections": frozenset({"ospf"})},
    )})
    gateway = session.gateway(
        case=case, capabilities=containerlab_capabilities(),
        observations=InMemoryObservationStore(),
        permissions=ReadPermissionPolicy({READ_CLI}, allowed_config_sections={"ospf"}),
    )
    obs = await gateway.read(ReadRequest(
        case_id=case.case_id, request_id="denied-config", device="CE",
        operation=READ_CLI, args={"command": "show running-config ospfd"},
    ))
    assert obs.status is ObservationStatus.PERMISSION_DENIED
    assert not log.exists()


@pytest.mark.asyncio
async def test_transport_rejects_non_vtysh_argv_prefix(tmp_path: Path) -> None:
    docker_cli, log = _fake_docker_cli(tmp_path, exec_stdout="ok")
    transport = DockerExecTransport(ENDPOINT, executable=str(docker_cli))
    with pytest.raises(LabConfigurationError, match="argv prefix"):
        await transport.exec_read_only(
            CONTAINER_ID,
            ("sh", "-c", "cat /etc/passwd"),
            allowed_argv_prefixes=(("vtysh", "-c"),),
        )
    assert not log.exists()


@pytest.mark.asyncio
async def test_read_cli_timeout_and_empty_output_semantics(tmp_path: Path) -> None:
    # Timeout preserves TIMED_OUT
    docker_cli, _ = _fake_docker_cli(tmp_path, exec_stdout="", sleep_s=4)
    session = ContainerlabSession(
        topology=ContainerlabTopology(LAB, NODES),
        transport=DockerExecTransport(ENDPOINT, timeout=2, executable=str(docker_cli)),
        raw_outputs=RawOutputStore(tmp_path / "raw", "case-p1-1"),
    )
    case = _make_case()
    gw = session.gateway(
        case=case,
        capabilities=containerlab_capabilities(),
        observations=InMemoryObservationStore(),
        permissions=ReadPermissionPolicy({READ_CLI}),
    )
    timed_out = await gw.read(
        ReadRequest(
            case_id=case.case_id,
            request_id="req-to",
            device="CE",
            operation=READ_CLI,
            args={"command": "show ip ospf neighbor json"},
        )
    )
    assert timed_out.status is ObservationStatus.TIMED_OUT
    assert timed_out.error_code == "COMMAND_TIMEOUT"

    # Empty output with exit_code=0 produces no Evidence (not an absence proof)
    docker_cli_empty, _ = _fake_docker_cli(tmp_path, exec_stdout="", exit_code=0)
    session_empty = ContainerlabSession(
        topology=ContainerlabTopology(LAB, NODES),
        transport=DockerExecTransport(ENDPOINT, executable=str(docker_cli_empty)),
        raw_outputs=RawOutputStore(tmp_path / "raw2", "case-p1-1"),
    )
    gw_empty = session_empty.gateway(
        case=case,
        capabilities=containerlab_capabilities(),
        observations=InMemoryObservationStore(),
        permissions=ReadPermissionPolicy({READ_CLI}),
    )
    empty_obs = await gw_empty.read(
        ReadRequest(
            case_id=case.case_id,
            request_id="req-empty",
            device="CE",
            operation=READ_CLI,
            args={"command": "show ip ospf neighbor json"},
        )
    )
    assert empty_obs.status is ObservationStatus.SUCCEEDED
    assert empty_obs.normalization_status == "UNSUPPORTED"
    assert empty_obs.request is not None
    result = ObservationInterpreter(containerlab_capabilities()).interpret_result(
        empty_obs.request, empty_obs
    )
    assert result.status is EvidenceReadStatus.ACQUIRED
    assert result.records[0].fact["kind"] == "raw_cli"
