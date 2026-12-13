"""Cross-vendor reference Skills stay advisory on the production Scoping wire."""

import json
from argparse import Namespace

import httpx
import openai
import test_runtime_p01 as runtime
from ctbench_p2_inputs import StaticReplay, user_payload
from test_scoping_capability_p2 import CORPUS

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource
from anthill.ctbench import CTBenchCase
from anthill.ctbench.session import CTBenchEnvironment
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY, SkillSessionState
from scripts.run_ctbench import _diagnose, _initial_scoping_limits

SKILL = "diagnostic.configuration_observation"


def test_all_migrated_vendor_examples_are_loadable():
    sections = {
        "configuration_observation": ("config-cli",),
        "device_health": ("health-cli",),
        "l2_adjacency": ("lldp-cli", "vlan-cli"),
        "interface_address": ("interface-cli", "ip-interface-cli"),
        "link_aggregation": ("aggregation-cli",),
        "mac_learning": ("mac-cli",),
        "stp": ("stp-cli",),
        "arp_nd": ("neighbor-cli",),
        "routing": ("routing-cli",),
        "ospf": ("ospf-cli",),
        "bgp": ("bgp-cli",),
        "vrrp": ("vrrp-cli",),
        "bfd": ("bfd-cli",),
        "dhcp": ("dhcp-cli",),
        "vxlan": ("vxlan-cli",),
        "srv6": ("srv6-cli",),
    }
    sources = {name: 0 for name in ("infra_maintenance", "l2_link", "l3_route", "adv_tunnel")}
    for topic, refs in sections.items():
        for section in refs:
            state = SkillSessionState(DEFAULT_SKILL_REGISTRY)
            result = state.load(f"diagnostic.{topic}", section)
            assert result.status == "LOADED"
            [item] = state.slices()[0]
            assert item.applicability_status == "PLATFORM_AGNOSTIC"
            assert not item.truncated
            assert all(vendor in item.content for vendor in ("Huawei", "Cisco", "H3C"))
            assert "LIST_COMMANDS" in item.content
            assert "http://" not in item.content and "requests.post" not in item.content
            [source] = [name for name in sources if f"skills/{name}/SKILL.md" in item.content]
            sources[source] += sum(
                line.startswith("| ") and "`" in line for line in item.content.splitlines()
            )
    assert sources == {"infra_maintenance": 5, "l2_link": 7, "l3_route": 13, "adv_tunnel": 9}


async def test_configuration_knowledge_reaches_wire_without_granting_cli(tmp_path, monkeypatch):
    root = CORPUS / "37"
    replay = StaticReplay({}, devices=tuple(d.name for d in root.iterdir() if d.is_dir()),
                          question_number=37)
    wire, errors = [], []

    def respond(request):
        try:
            body = json.loads(request.content)
            wire.append(body)
            turn = len(wire)
            context = user_payload(body)["context_pack"]
            assert "learn" in {tool["function"]["name"] for tool in body["tools"]}
            if turn == 1:
                entry = next(row for row in context["skill_catalog"] if row["skill_id"] == SKILL)
                assert "config-cli" in entry["references"]
                assert not context.get("knowledge_slices")
                return runtime.tools_reply("learn", {"skill_id": SKILL})
            if turn == 2:
                [main] = [row for row in context["knowledge_slices"] if row["skill_id"] == SKILL]
                assert main["section_id"] == "SKILL"
                assert "A saved/startup configuration is not automatically" in main["content"]
                assert "not proof that a session was translated" in main["content"]
                return runtime.tools_reply("learn", {"skill_id": SKILL, "section": "config-cli"})
            if turn == 3:
                [ref] = [row for row in context["knowledge_slices"]
                         if row["section_id"] == "config-cli"]
                assert "display current-configuration" in ref["content"]
                assert "show running-config" in ref["content"]
                return runtime.tools_reply("observe", {
                    "device": "CORE_SW_01", "command": "show running-config",
                    "purpose": "Check that an example cannot confer device command authority.",
                })
            assert turn == 4
            assert any(
                "COMMAND_FAMILY_DENIED" in (msg.get("content") or "")
                for msg in body["messages"] if msg["role"] == "tool"
            )
            return runtime.tools_reply("handoff", {"handoff_readiness": "PARTIAL",
                                                   "limitations": ["No observation was acquired."]})
        except Exception as exc:
            errors.append(exc)
            raise

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False),
    ))
    store = SQLiteDomainStore(tmp_path / "state.sqlite3")
    args = Namespace(model="deepseek-flash", scoping_research=False, scoping_wide_topology=True)
    result = await _diagnose(
        args, CTBenchCase.load(CORPUS / "q37_full_question_information.json"), store,
        {"OPENAI_API_KEY": "fixture", "OPENAI_BASE_URL": "https://fixture.invalid/v1"},
        CTBenchEnvironment.from_captures(replay, 37, root), "case:configuration-skill:",
        scoping_only=True, scoping_limits=_initial_scoping_limits(args),
    )
    if errors:
        raise errors[0]
    assert len(wire) == 4 and not replay.reads
    with store.transaction(write=False) as tx:
        _, ledger = tx.budget(result.case_id, "VERIFICATION")
        assert ledger.used.get(BudgetResource.NETWORK_READ, 0) == 0
        assert not tx.observations(result.case_id)
