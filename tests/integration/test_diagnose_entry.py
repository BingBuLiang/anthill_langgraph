"""CLI initialization with real policy, deployment discovery and a fake Docker process."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from anthill.host.resources import BudgetResource
from anthill.case.records import CaseStatus
from anthill.entrypoints.cli import main
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

LAB = "ebgp-evidence-p0"
ENDPOINT = "ssh://server4"
ENGINE_ID = "engine-abc"
CONTAINER_ID = "b" * 64
PREFIX = "10.10.10.0/24"
NODES = ("client", "ce", "isp", "origin", "server")

def ps_row(node: str) -> str:
    return json.dumps([f"clab-{LAB}-{node}", LAB, node])

def inspect_row(node: str = "ce", *, state: str = "running") -> str:
    return json.dumps(
        [
            CONTAINER_ID,
            f"/clab-{LAB}-{node}",
            "frrouting/frr@sha256:990e83490108b686fd6df3b1cafa6bdbb2714acb00eedb9a89693946f46f45ce",
            state,
            LAB,
            node,
        ]
    )

def route_json(*, present: bool) -> str:
    routes: dict[str, list[dict[str, object]]] = {}
    if present:
        routes[PREFIX] = [
            {
                "valid": True,
                "bestpath": True,
                "network": PREFIX.split("/")[0],
                "prefixLen": int(PREFIX.split("/")[1]),
                "nexthops": [{"ip": "192.0.2.1"}],
            }
        ]
    return json.dumps(
        {
            "vrfId": 0,
            "vrfName": "default",
            "tableVersion": 7,
            "routerId": "10.10.10.1",
            "localAS": 65010,
            "routes": routes,
        }
    )

def scenario(*, present: bool) -> dict[str, object]:
    return {
        "endpoint": ENDPOINT,
        "info": {"stdout": json.dumps(ENGINE_ID)},
        "ps": {"stdout": "\n".join(ps_row(node) for node in NODES) + "\n"},
        "inspect": {"stdout": inspect_row()},
        "exec": {"stdout": route_json(present=present)},
    }

def write_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker_cli: Path, *, workbench: str | None = "true",
) -> Path:
    for key in (
        "ANTHILL_NETWORK_MODE",
        "ANTHILL_CONTAINERLAB_NAME",
        "ANTHILL_DOCKER_ENDPOINT",
        "ANTHILL_DOCKER_ENGINE_ID",
        "ANTHILL_DOCKER_CLI",
        "ANTHILL_WORKBENCH_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / ".env"
    path.write_text(
        "ANTHILL_NETWORK_MODE=containerlab\n"
        f"ANTHILL_CONTAINERLAB_NAME={LAB}\n"
        f"ANTHILL_DOCKER_ENDPOINT={ENDPOINT}\n"
        f"ANTHILL_DOCKER_ENGINE_ID={ENGINE_ID}\n"
        f"ANTHILL_DOCKER_CLI={docker_cli}\n"
        + (f"ANTHILL_WORKBENCH_ENABLED={workbench}\n" if workbench is not None else ""),
        encoding="utf-8",
    )
    return path

_DEFAULT_QUESTION = "Destination 10.9.9.9 is unreachable from CE."

def write_scenario(tmp_path: Path, question: str = _DEFAULT_QUESTION) -> Path:
    # 注意文件名不能与假 Docker CLI 的 scenario.json 冲突。
    path = tmp_path / "case.json"
    path.write_text(
        json.dumps({"scenario_id": "scenario:f1", "task": {"id": 1, "question": question}}),
        encoding="utf-8",
    )
    return path

def diagnose_args(
    tmp_path: Path,
    dotenv: Path,
    *,
    devices=("CE",),
    question: str = _DEFAULT_QUESTION,
):
    args = [
        "diagnose",
        "--input",
        str(write_scenario(tmp_path, question)),
        "--dotenv",
        str(dotenv),
        "--execute",
        "--case-id",
        "case:entry-test",
    ]
    for device in devices:
        args += ["--request-device", device]
    return args

def test_preview_needs_no_lab_or_plan(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)

    code = main(
        [
            "diagnose",
            "--input",
            str(write_scenario(tmp_path)),
            "--request-device",
            "CE",
            "--exclude-fault-target",
            "ISP",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "PREVIEW_ONLY"
    assert payload["command"]["requested_read_devices"] == ["CE"]
    assert payload["command"]["excluded_fault_targets"] == ["ISP"]
    assert payload["interpretation"]["goal"]["symptoms"]
    assert "verification_plan" not in payload


@pytest.mark.parametrize("workbench", [None, "false", "true"])
@pytest.mark.parametrize("devices", [(), ("CE",)])
def test_execute_without_model_only_initializes_the_case(
    tmp_path, capsys, fake_docker, monkeypatch, devices, workbench,
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary, workbench=workbench)

    code = main(diagnose_args(tmp_path, dotenv, devices=devices))

    assert code == 0, capsys.readouterr().err
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == CaseStatus.CREATED.value
    assert result["diagnosis_ref"] is None
    pack = result["context_pack"]
    if workbench == "true":
        assert set(pack["task_constraints"]["readable_devices"]) == (
            set(devices) if devices else {node.upper() for node in NODES}
        )
        assert pack["investigation_scope"]["observation_targets"] == ["CE"]
    else:
        assert pack is None
    answer = result["rendered_answer"]
    # 只完成了任务解释、策略核定与初始范围初始化。
    assert "task contract: case:entry-test" in answer
    assert "goal: ROOT_CAUSE_ANALYSIS @ CONFIGURATION_LEVEL" in answer
    assert "observation: CE" in answer
    assert "General Diagnosis" in answer
    # 没有 Claim Plan 就不应发生任何设备读取。
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert verbs == ["info", "ps"]


@pytest.mark.parametrize("show_topology", [False, True])
def test_reported_topology_becomes_a_local_network_context(
    tmp_path, capsys, fake_docker, monkeypatch, show_topology
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    question = json.loads(
        (Path(__file__).resolve().parents[2] / "examples" / "ebgp_evidence_p0_f1.json").read_text(
            encoding="utf-8"
        )
    )["task"]["question"]

    state = tmp_path / "state.sqlite3"
    args = diagnose_args(tmp_path, dotenv, question=question) + ["--state-db", str(state)]
    if show_topology:
        args += ["--topology-show"]
    code = main(args)

    output = capsys.readouterr()
    assert code == 0, output.err
    result = json.loads(output.out)
    answer = result["rendered_answer"]
    topology_json = tmp_path / "topology_pool.json"
    topology_svg = tmp_path / "topology_pool.svg"
    if show_topology:
        from xml.etree.ElementTree import parse

        with SQLiteDomainStore(state, read_only=True).transaction(write=False) as tx:
            pool = tx.topology(result["case_id"])
        assert len(pool.edges) == 4
        assert json.loads(topology_json.read_text()) == pool.model_dump(mode="json")
        assert "REPORTED_CONNECTIVITY" in list(parse(topology_svg).getroot().itertext())
        assert f"topology_pool_svg={topology_svg}" in output.err
        assert topology_json.stat().st_mode & 0o077 == 0
        assert topology_svg.stat().st_mode & 0o077 == 0
    else:
        assert not topology_json.exists() and not topology_svg.exists()
    # 节点清单里的五台设备不会自动连成一条链；只有 η 里的连接陈述才成边。
    # 设备级报告只得到 REPORTED_CONNECTIVITY，不是接口级 PHYSICAL_LINK。
    assert "topology (5 nodes, 4 edges)" in answer
    assert (
        any(
            f"REPORTED_CONNECTIVITY [USER_REPORTED] DEVICE(device={left}) — DEVICE(device={right})"
            in answer for left, right in (("CLIENT", "CE"), ("CE", "CLIENT"))
        )
    )
    _assert_only_model_expressible("PHYSICAL_LINK", answer)
    assert "refs: reported-context:0" in answer
    assert "gaps: (none)" in answer
    # 这只是初始化：没有设备读取，也没有任何结论。
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert verbs == ["info", "ps"]

def test_topology_export_requires_executed_persisted_case(tmp_path, capsys):
    with pytest.raises(SystemExit) as rejected:
        main(["--topology-show", "--input", str(tmp_path / "not-opened.json")])
    assert rejected.value.code == 2
    assert "--topology-show requires --execute and --state-db" in capsys.readouterr().err


def test_empty_scope_is_reported_instead_of_reading_every_device(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)

    # 只说“不可达”，没有任何设备名：症状合法，但还没有可定位的对象。
    code = main(diagnose_args(tmp_path, dotenv, question="Destination is unreachable."))

    assert code == 0, capsys.readouterr().err
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == CaseStatus.CREATED.value
    answer = result["rendered_answer"]
    assert "readiness: DISCOVERY_REQUIRED" in answer
    assert "observation: (none)" in answer
    # 绑定不上对象时一个设备也不读：不能把“不知道”当成“全都能读”。
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert verbs == ["info", "ps"]


def test_cli_exclusion_reaches_the_contract_without_blocking_reads(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)

    code = main(diagnose_args(tmp_path, dotenv) + ["--exclude-fault-target", "CE"])

    assert code == 0, capsys.readouterr().err
    answer = json.loads(capsys.readouterr().out)["rendered_answer"]
    assert "readable: CE" in answer
    assert "excluded-fault-targets: CE" in answer
    # 排除归因不禁止读取；但没有任何设备还能被认定为故障根因。
    assert "fault-search: (none)" in answer


def test_output_spec_shapes_the_presentation_without_inventing_a_conclusion(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    question = (
        "Destination 10.10.10.0/24 is unreachable from CE. "
        "Output format: fault-node;destination-IP;fault-reason. "
        "Choose fault-reason from these categories: route-advertisement, forwarding."
    )

    code = main(diagnose_args(tmp_path, dotenv, question=question))

    assert code == 0, capsys.readouterr().err
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "CREATED" and payload["diagnosis_result"] is None
    answer = payload["rendered_answer"]
    assert "output spec: format=LINE_RECORDS" in answer
    assert "fields=fault-node;destination-IP;fault-reason" in answer
    assert "reasons=route-advertisement,forwarding" in answer
    # 没有 L5 结论时不得为了凑格式编造 fault-node / fault-reason。


def test_device_outside_the_deployed_lab_is_refused_before_exec(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)

    code = main(diagnose_args(tmp_path, dotenv, devices=("RR1",)))

    assert code == 2
    assert "not deployed in this lab: RR1" in capsys.readouterr().err
    # 只做了 Engine 核对与节点发现，没有 inspect/exec，也没有创建 Case。
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert verbs == ["info", "ps"]


# --------------------------------------------------------------- scoping agent

_UNCLEAR_QUESTION = "Traffic from the client to 10.10.10.0/24 never arrives; please take a look."


def test_preview_reports_deterministic_gaps_without_a_lab(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)

    code = main(
        [
            "diagnose",
            "--input",
            str(write_scenario(tmp_path, "Output format: fault-node;fault-reason.")),
            "--request-device",
            "CE",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["interpretation"]["goal"] is None
    assert payload["interpretation_state"] == "DETERMINISTIC_ONLY"
    assert payload["gaps"] == ["NO_SYMPTOM"]
    # 预览不连接实验，因此生效策略仍待核定。
    assert payload["effective_policy"] == "PENDING_HOST_RESOLUTION"


def test_question_without_a_symptom_is_refused_when_no_agent_is_configured(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)

    code = main(diagnose_args(tmp_path, dotenv, question=_UNCLEAR_QUESTION))

    assert code == 2
    err = capsys.readouterr().err
    assert "no identifiable fault symptom" in err
    assert "NO_SYMPTOM" in err


def _assert_only_model_expressible(term: str, answer: str) -> None:
    r"""P0-3：某关系类型只能出现在“模型可表达”面，绝不能出现在“已观察到”面。

    能力透明投影把“模型能表达”与“本案例已观察到”分成两行：模型能表达
    `PHYSICAL_LINK` ≠ 本案例观察到了物理链路。该断言锁定这一点。
    """
    lines = answer.splitlines()
    model = [
        line for line in lines
        if line.lstrip().startswith("model-expressible relation-types:")
    ]
    observed = [
        line for line in lines if line.lstrip().startswith("observed relation-types:")
    ]
    assert model and any(term in line for line in model), f"{term} should be expressible"
    assert all(term not in line for line in observed), f"{term} must not be listed as observed"


def _peer_summary(total_peers: int = 1) -> str:
    r"""READ_BGP_PEER_STATUS 的合法回显；用于成功的邻居摘要读取。"""
    return json.dumps(
        {
            "vrfId": 0,
            "vrfName": "default",
            "routerId": "10.10.10.1",
            "localAS": 65000,
            "peers": {"192.0.2.2": {"remoteAs": 65001, "state": "Established"}},
            "totalPeers": total_peers,
            "displayedPeers": 1,
        }
    )


def test_initialization_reads_nothing(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    r"""没有 BGP 提示时不产生协议级需求，也不读设备：方向不能靠猜。"""
    scenario_data = scenario(present=False)
    scenario_data["exec"] = {"stdout": _peer_summary()}
    fake_docker.configure(scenario_data)
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)

    code = main(diagnose_args(tmp_path, dotenv))

    assert code == 0, capsys.readouterr().err
    result = json.loads(capsys.readouterr().out)
    pack = result["context_pack"]
    assert pack["investigation_scope"]["protocol_domains"] == []
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert verbs.count("exec") == 0


def test_initialization_preserves_protocol_without_network_reads(
    tmp_path, capsys, fake_docker, monkeypatch,
) -> None:
    scenario_data = scenario(present=False)
    scenario_data["exec"] = {"stdout": _peer_summary()}
    fake_docker.configure(scenario_data)
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    code = main(
        diagnose_args(tmp_path, dotenv, question="BGP peer on CE is down.")
        + ["--state-db", str(tmp_path / "initialized.sqlite3")]
    )

    assert code == 0, capsys.readouterr().err
    result = json.loads(capsys.readouterr().out)
    pack = result["context_pack"]
    assert result["status"] == "CREATED"
    assert result["diagnosis_ref"] is None and result["diagnosis_result"] is None
    assert pack["investigation_scope"]["protocol_domains"] == ["bgp"]
    assert "context_needs" not in pack
    assert pack["budget_stage"] == "INITIALIZATION"
    assert pack["remaining_budget"]["NETWORK_READ"] == 0
    assert "discovery_feedback" not in pack
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert "exec" not in verbs
    with SQLiteDomainStore(tmp_path / "initialized.sqlite3").transaction(write=False) as tx:
        assert tx.evidence(result["case_id"]) == ()
        assert tx.observations(result["case_id"]) == ()
        assert tx.topology(result["case_id"]).edges == {}
        assert tx.get(result["case_id"]).status is CaseStatus.CREATED
        assert tx.budget(result["case_id"])[1].limits == {
            BudgetResource.NETWORK_READ: 0,
        }
        assert tx.execution(result["case_id"])[0] is None


@pytest.mark.parametrize("options", [
    [], ["--execute", "--diagnosis"], ["--diagnosis", "--export-graphs"],
])
def test_resume_rejects_invalid_mode_before_opening_database(
    tmp_path, capsys, monkeypatch, options,
):
    def unexpected(*args, **kwargs):
        pytest.fail("An invalid recovery mode must fail in argument parsing")

    monkeypatch.setattr("anthill.entrypoints.cli.SQLiteDomainStore", unexpected)
    monkeypatch.setattr("anthill.entrypoints.cli.build_application", unexpected)
    with pytest.raises(SystemExit) as exc:
        main(["resume", "--case-id", "case:entry-test", "--state-db",
              str(tmp_path / "state.db"), *options])
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "usage: anthill resume" in error
    for mode in ("--diagnosis", "--execute", "--export-graphs"):
        assert mode in error
