r"""单 Peer 会话状态的端到端验证（Step 1-d）。

链路与 `test_diagnose_entry` 相同：

``.env`` -> `LabEnvironment` -> 节点发现 -> Host 授权 -> `TaskContract`
-> `VerificationAssignment` -> `HypothesisVerificationAgent`
-> `GatekeepingReadGateway` -> 假 Docker CLI -> `ObservationRecord`
-> `EvidenceRecord` -> `core.equals.v1` -> `VerificationFinding`

只有 Docker 进程是假的；argv 组装、命令编译、JSON 解析、授权、预算、证据适用性
与判定全部是真实代码。

**本文件要钉住的三件事**

1. **TRUE / FALSE / UNKNOWN 都可复现**：同一份代码路径下，设备报 `Established`
   给 `TRUE`，报 `Active` 给 `FALSE`，读不到状态给 `UNKNOWN`。三者不是三种分支
   特判，而是同一条“显式属性比较”判定的三种输入。
2. **精确查询，不枚举**：整个 Case 里唯一一次设备读取是第一类命令
   `show bgp neighbors <peer> json`。若哪天真退化成先 `summary` 再挑，
   这里的 argv 断言会先失败。
3. **负向断言翻的是断言，不是谓词**：`NOT EQUALS(...)` 在观测到 `Active` 时
   `predicate_truth=FALSE` 而 `assertion_truth=TRUE`。若 Checker 自己翻一次、
   Runtime 再翻一次，这一条会立刻退化成“负向断言永远成立”。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from anthill.contracts.enums import CaseStatus
from anthill.entrypoints.cli import main

LAB = "ebgp-evidence-p0"
ENDPOINT = "ssh://server4"
ENGINE_ID = "engine-abc"
CONTAINER_ID = "b" * 64
NODES = ("client", "ce", "isp", "origin", "server")
DEVICE = "CE"
PEER = "192.0.2.2"
QUESTION = "Destination 10.9.9.9 is unreachable from CE."


def ps_row(node: str) -> str:
    return json.dumps([f"clab-{LAB}-{node}", LAB, node])


def inspect_row(node: str = "ce") -> str:
    return json.dumps(
        [
            CONTAINER_ID,
            f"/clab-{LAB}-{node}",
            "frrouting/frr@sha256:990e83490108b686fd6df3b1cafa6bdbb2714acb00eedb9a89693946f46f45ce",
            "running",
            LAB,
            node,
        ]
    )


def peer_detail(*, state: str | None = "Established", peer: str = PEER) -> str:
    r"""按实测 FRR 形状构造回显：顶层键是邻居地址，没有 ``peer`` 字段。"""
    body: dict[str, object] = {
        "remoteAs": 65001,
        "localAs": 65000,
        "lastResetDueTo": "Waiting for NHT",
    }
    if state is not None:
        body["bgpState"] = state
    return json.dumps({peer: body})


def neighbour_listing() -> str:
    r"""邻居清单的 JSON 形状（四段枚举域）。

    本文件**任何**用例都不该收到这个回显：单 Peer 断言不能靠枚举回答。把它写进
    场景是为了让“读错了命令”这件事表现为解析失败或明确的状态不符，而不是
    悄悄被当成正确答案。
    """
    return json.dumps(
        {
            "peers": {
                PEER: {"remoteAs": 65001, "state": "Established"},
                "192.0.2.6": {"remoteAs": 65002, "state": "Active"},
            },
            "totalPeers": 2,
            "displayedPeers": 2,
        }
    )


def scenario(*, stdout: str) -> dict[str, object]:
    return {
        "endpoint": ENDPOINT,
        "info": {"stdout": json.dumps(ENGINE_ID)},
        "ps": {"stdout": "\n".join(ps_row(node) for node in NODES) + "\n"},
        "inspect": {"stdout": inspect_row()},
        "exec": {"stdout": stdout},
    }


def write_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker_cli: Path) -> Path:
    for key in (
        "ANTHILL_NETWORK_MODE",
        "ANTHILL_CONTAINERLAB_NAME",
        "ANTHILL_DOCKER_ENDPOINT",
        "ANTHILL_DOCKER_ENGINE_ID",
        "ANTHILL_DOCKER_CLI",
    ):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / ".env"
    path.write_text(
        "ANTHILL_NETWORK_MODE=containerlab\n"
        f"ANTHILL_CONTAINERLAB_NAME={LAB}\n"
        f"ANTHILL_DOCKER_ENDPOINT={ENDPOINT}\n"
        f"ANTHILL_DOCKER_ENGINE_ID={ENGINE_ID}\n"
        f"ANTHILL_DOCKER_CLI={docker_cli}\n",
        encoding="utf-8",
    )
    return path


def write_case(tmp_path: Path, question: str = QUESTION) -> Path:
    path = tmp_path / "case.json"
    path.write_text(
        json.dumps({"scenario_id": "scenario:peer", "task": {"id": 1, "question": question}}),
        encoding="utf-8",
    )
    return path


def write_peer_plan(
    tmp_path: Path,
    *,
    expected: str = "Established",
    polarity: str | None = None,
    peer: str = PEER,
) -> Path:
    claim: dict[str, object] = {
        "predicate": "EQUALS",
        "subject": {
            "object_type": "BGP_PEER",
            "identity": {
                "device": DEVICE,
                "vrf": "default",
                "afi_safi": "ipv4",
                "peer": peer,
            },
        },
        "args": {"attribute": "session_state", "expected": expected},
        "scope": {"device": DEVICE},
    }
    if polarity is not None:
        claim["polarity"] = polarity
    path = tmp_path / "plan.json"
    path.write_text(
        json.dumps(
            [
                {"action": {
                    "kind": "EVALUATE",
                    "claims": [
                        {
                            "role": "DECISIVE",
                            "relevance": (
                                "Decide whether the BGP session to the peer is established; "
                                "this is a session FSM state, not a per-AFI route-exchange claim."
                            ),
                            "claim": claim,
                        }
                    ],
                }}
            ]
        ),
        encoding="utf-8",
    )
    return path


def device_commands(calls: list[list[str]]) -> list[str]:
    r"""从假 CLI 的 argv 日志里取出真正下发给设备的命令。

    ``--host`` 是全局前缀（`["--host", <endpoint>, "exec", <container>, "vtysh", "-d", ...]`），
    不是子命令名，因此要先跳过它再看动词。
    """
    commands: list[str] = []
    for call in calls:
        rest = call[2:] if call[0] == "--host" else call
        if rest and rest[0] == "exec":
            commands.append(call[-1])
    return commands


def only_exec_command(calls: list[list[str]]) -> str:
    r"""断言整个 Case 只读了一次设备，并返回那条命令。"""
    commands = device_commands(calls)
    assert len(commands) == 1, commands
    return commands[0]


def run_case(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fake_docker,
    monkeypatch: pytest.MonkeyPatch,
    *,
    stdout: str,
    expected: str = "Established",
    polarity: str | None = None,
) -> tuple[dict[str, object], list[list[str]]]:
    fake_docker.configure(scenario(stdout=stdout))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    code = main(
        [
            "diagnose",
            "--input",
            str(write_case(tmp_path)),
            "--dotenv",
            str(dotenv),
            "--execute",
            "--case-id",
            "case:peer-test",
            "--plan",
            str(write_peer_plan(tmp_path, expected=expected, polarity=polarity)),
            "--request-device",
            DEVICE,
        ]
    )
    assert code == 0, capsys.readouterr().err
    return json.loads(capsys.readouterr().out), fake_docker.calls()


def latest_finding(result: dict[str, object]) -> dict[str, object]:
    r"""`finding_summary` 的首项是当前裁决；其后是历史上被取代的 Finding。"""
    summary = result["context_pack"]["finding_summary"]  # type: ignore[index]
    assert isinstance(summary, list)
    return summary[0]


def test_peer_established_returns_true(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    r"""设备报 `Established`，`EQUALS(session_state, Established)` 得 `TRUE`。"""
    result, calls = run_case(
        tmp_path, capsys, fake_docker, monkeypatch, stdout=peer_detail(state="Established")
    )

    summary = latest_finding(result)
    assert summary["claim"]["predicate"] == "EQUALS"
    assert summary["claim"]["args"] == {
        "attribute": "session_state",
        "expected": "Established",
    }
    assert summary["claim"]["subject"]["identity"]["peer"] == PEER
    assert summary["finding"]["predicate_truth"] == "TRUE"
    assert summary["finding"]["assertion_truth"] == "TRUE"
    # 正向见证：引用落在正向上，不是“没有负向证据所以为真”。
    assert summary["finding"]["positive_evidence_refs"]
    assert summary["finding"]["negative_evidence_refs"] == []
    assert "predicate=TRUE" in result["rendered_answer"]

    # 见证是一条会话观测，不是一条路由/地址族观测：域是五段会话域，语义模型版本
    # 是会话版本，而且能力自认 OPEN_WORLD（单对象读取不可能证明别的 Peer 不存在）。
    (evidence,) = result["context_pack"]["evidence_summary"]
    assert json.loads(evidence["subject_key"]) == [
        "BGP_PEER",
        DEVICE,
        "default",
        "ipv4",
        PEER,
    ]
    assert evidence["semantic_model_version"] == "bgp-peer-session-v1"
    assert evidence["coverage"]["negative_proof"] == "OPEN_WORLD"

    # 精确查询：一次读取，命令里带着被请求的地址，没有枚举邻居清单。
    assert only_exec_command(calls) == f"show bgp neighbors {PEER} json"
    assert all("summary" not in command for command in device_commands(calls))


def test_peer_active_returns_false(tmp_path, capsys, fake_docker, monkeypatch) -> None:
    r"""设备报 `Active`：显式不等即 `FALSE`，不需要任何闭域前提。"""
    result, calls = run_case(
        tmp_path, capsys, fake_docker, monkeypatch, stdout=peer_detail(state="Active")
    )

    summary = latest_finding(result)
    assert summary["finding"]["predicate_truth"] == "FALSE"
    assert summary["finding"]["assertion_truth"] == "FALSE"
    # 负向见证是“观测到另一个取值”，不是“没观测到任何取值”。
    assert summary["finding"]["negative_evidence_refs"]
    assert summary["finding"]["positive_evidence_refs"] == []
    # 只有真正读到状态才可能给出 FALSE；UNKNOWN 不会被写成 FALSE。
    assert result["status"] == CaseStatus.ABSTAINED.value
    assert "predicate=FALSE" in result["rendered_answer"]

    assert only_exec_command(calls) == f"show bgp neighbors {PEER} json"


def test_negative_claim_inverts_assertion_not_predicate_truth(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    r"""`NOT EQUALS(...)`：谓词仍是 `FALSE`，被翻转的只有断言真值。

    这条用例守护的是“只翻一次”。若 Checker 在 `EqualsCheckResult` 里也带一份
    断言真值，`NOT EQUALS` 会被翻两次，回到“负向断言恒真”。
    """
    result, _ = run_case(
        tmp_path,
        capsys,
        fake_docker,
        monkeypatch,
        stdout=peer_detail(state="Active"),
        polarity="NEGATIVE",
    )

    summary = latest_finding(result)
    assert summary["claim"]["polarity"] == "NEGATIVE"
    # 谓词真值描述的是“这个会话是不是 Established”，与断言怎么写无关。
    assert summary["finding"]["predicate_truth"] == "FALSE"
    assert summary["finding"]["assertion_truth"] == "TRUE"
    # 断言为真并没有换来新的正向证据：见证仍然是“观测到 Active”。
    assert summary["finding"]["positive_evidence_refs"] == []
    assert summary["finding"]["negative_evidence_refs"]
    # 报告里的 predicate 字段只反映基础谓词，不跟着断言翻。
    assert "predicate=FALSE" in result["rendered_answer"]


def test_empty_peer_response_returns_unknown(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    r"""空回显：读取失败，结果是 `UNKNOWN`，不是 `FALSE`，更不是 `Idle`。"""
    result, calls = run_case(tmp_path, capsys, fake_docker, monkeypatch, stdout="")

    summary = latest_finding(result)
    assert summary["finding"]["predicate_truth"] == "UNKNOWN"
    assert summary["finding"]["assertion_truth"] == "UNKNOWN"
    # 没有见证就没有引用：UNKNOWN 不许借用任何 evidence 来“看起来有依据”。
    assert summary["finding"]["evidence_refs"] == []
    # 而且它能说清自己缺什么：需求仍未满足，并带一条原因。
    assert "bgp_peer.session_state" in summary["finding"]["missing_requirements"]
    assert summary["finding"]["unresolved_reason"]
    assert result["status"] == CaseStatus.ABSTAINED.value
    assert "predicate=UNKNOWN" in result["rendered_answer"]

    assert only_exec_command(calls) == f"show bgp neighbors {PEER} json"


def test_missing_bgp_state_returns_unknown(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    r"""回显认可了 Peer，但没有会话状态：`UNKNOWN`。

    这是本步最容易写错的一处：设备“没报状态”与“报 Idle”是两件事。缺字段必须
    在能力层直接失败（1-b 的 `test_missing_peer_state_is_a_contract_violation_not_an_idle_peer`），
    不能在这里被补成 `Idle` 再判成 `FALSE`。
    """
    result, _ = run_case(
        tmp_path, capsys, fake_docker, monkeypatch, stdout=peer_detail(state=None)
    )

    summary = latest_finding(result)
    assert summary["finding"]["predicate_truth"] == "UNKNOWN"
    assert summary["finding"]["evidence_refs"] == []
    assert summary["claim"]["args"]["expected"] == "Established"
    # 这条读取在能力层就失败了，因此根本没有进入“证据适用”判断：
    # 原因是“没有可用的会话证据”，而不是“证据里没有这个属性”。
    assert "no applicable peer session evidence" in summary["finding"][
        "unresolved_reason"
    ].lower()
    assert "predicate=UNKNOWN" in result["rendered_answer"]


def test_neighbour_listing_cannot_answer_an_exact_peer_claim(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    r"""把邻居清单当成回显送进来，也不能凭“清单里有它”判定 Established。

    枚举域是 `["BGP_PEER", device, vrf, afi_safi]`，本断言要求的是五段会话域。
    即使设备真的返回了这张清单，也无法构成单 Peer 证据——这条用例把这个结构
    差异放在端到端链路上再验一次。
    """
    result, _ = run_case(
        tmp_path, capsys, fake_docker, monkeypatch, stdout=neighbour_listing()
    )

    summary = latest_finding(result)
    assert summary["finding"]["predicate_truth"] == "UNKNOWN"
    assert summary["finding"]["evidence_refs"] == []
    assert "predicate=TRUE" not in result["rendered_answer"]
