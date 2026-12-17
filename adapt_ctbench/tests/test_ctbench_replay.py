"""Offline regression tests: replay provenance, isolation, and graph integration.

Run: python -m unittest discover -s tests -p test_ctbench_replay.py -v
All network connects are blocked; model-run functions are mocked where needed.
"""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import socket
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from ctbench_driver import CTBenchResolver, split_device

# Graph construction must not contact model providers, even on import.
with patch.object(socket.socket, "connect", side_effect=AssertionError("network disabled")), patch.object(socket, "create_connection", side_effect=AssertionError("network disabled")):
    import graph
from agents.models import (
    ActionAnalyzerDependencies, ActionExecutorOutput, FaultSummary,
    ResultSummary, TroubleshootingStep,
)

SERVER = '''
from pathlib import Path
COMMAND_CACHE = {}
QUESTION_DIRS = set()
DEVICE_VENDOR_MAP = {"D1": "huawei", "D2": "huawei"}
_QUESTION_LIMITS_CONFIG = {"question_1": {"no_permission": {"display denied": ["D1"]}}}
COMMAND_TREE_HUAWEI = {}
VENDOR_TREES = {"huawei": COMMAND_TREE_HUAWEI}
def _preload_command_outputs(base_dir):
    for path in Path(base_dir).glob("*/*/*.txt"):
        COMMAND_CACHE[path.relative_to(base_dir).as_posix()] = path.read_text(encoding="utf-8")
    return len(COMMAND_CACHE)
def walk_tree(words, tree):
    text = " ".join(words)
    if text.startswith("dis "):
        text = "display " + text[4:]
    if text in ("display invalid", "display incomplete", "display ambiguous"):
        return text.split()[-1], 1, None
    if not text.startswith("display "):
        return "invalid", 0, None
    return "valid", None, text
def generate_cli_error(vendor, device, command, status, error_idx):
    return f"<{device}> {command}\\nCLI {status} at {error_idx}"
'''


def make_source(root: Path, marker: str = "source-a") -> Path:
    root.mkdir(parents=True)
    (root / "server_clean_c.py").write_text(SERVER, encoding="utf-8")
    for question in (1, 2):
        for device in ("D1", "D2"):
            directory = root / str(question) / device
            directory.mkdir(parents=True)
            (directory / "display_version.txt").write_text(f"{marker} Q{question} {device}\n", encoding="utf-8")
            (directory / "display_empty.txt").write_text("", encoding="utf-8")
    return root


class OfflineCase(unittest.TestCase):
    def setUp(self):
        # Windows asyncio creates a local socket pair for wakeups. Create the
        # event loop before blocking outbound connects; all test work is blocked.
        self.loop = asyncio.new_event_loop()
        self.addCleanup(self.loop.close)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(socket.socket, "connect", side_effect=AssertionError("network disabled")))
        self.stack.enter_context(patch.object(socket, "create_connection", side_effect=AssertionError("network disabled")))
        self.tmp = self.stack.enter_context(tempfile.TemporaryDirectory(prefix="adapt-replay-test-"))
        self.root = make_source(Path(self.tmp) / "a")
        self.stack.enter_context(patch.dict(os.environ, {"CTBENCH_DATA_ROOT": str(self.root), "CTBENCH_SERVER_SOURCE": ""}))
        self.stack.enter_context(patch.object(graph, "_CTBENCH_RESOLVER", None))
        self.stack.enter_context(patch.object(graph, "_CTBENCH_RESOLVER_KEY", None))
        self.resolver = CTBenchResolver(1, self.root)

    def run_async(self, coroutine):
        return self.loop.run_until_complete(coroutine)

    def step(self, commands):
        return TroubleshootingStep(
            description="Offline replay check", action_type="diagnostic", commands=commands,
            output_expectation="Recorded output", requires_approval=False,
        )

    def state(self, commands=None):
        step = self.step(commands or ["display version"])
        return {
            "settings": {"ctbench_mode": True, "simulation_mode": True, "ctbench_primary_device": "D1"},
            "fault_summary": FaultSummary(hostname="D1"),
            "device_facts": self.resolver.facts("D1"), "current_step": step,
            "current_step_index": 0, "action_plan_remaining": [step],
            "action_plan_history": [], "action_executor_history": [],
            "alert_raw_data": "offline fixture",
        }

    def execute(self, state):
        with patch.object(graph, "get_ctbench_resolver", return_value=self.resolver):
            return self.run_async(graph.run_action_executor_node(state, lambda _: None))

    def test_success_raw_text_and_json_metadata(self):
        result = self.resolver.resolve_result("D1", "  dis version  ")
        self.assertEqual(result.status, "success")
        self.assertEqual(result.requested_command, "  dis version  ")
        self.assertEqual(result.command, "dis version")
        self.assertEqual(result.canonical_command, "display version")
        self.assertEqual(result.requested_device, result.actual_device)
        self.assertEqual(result.cache_key, "1/D1/display_version.txt")
        self.assertTrue(result.capture_found)
        self.assertEqual(result.raw_output, "<D1> dis version\nsource-a Q1 D1\n")
        self.assertEqual(self.resolver.resolve("D1", "  dis version  "), result.raw_output)
        self.assertEqual(json.loads(json.dumps(result.to_dict()))["execution_mode"], "offline_replay")

    def test_unknown_device_is_not_replaced(self):
        with patch.object(self.resolver._m, "walk_tree", side_effect=AssertionError("must not parse unknown device")):
            result = self.resolver.resolve_result("TYPO", "display version")
        self.assertEqual(result.status, "unknown_device")
        self.assertEqual(result.requested_device, "TYPO")
        self.assertIsNone(result.actual_device)
        self.assertIsNone(result.cache_key)
        self.assertFalse(result.success)
        self.assertNotIn("source-a", result.raw_output)

    def test_unknown_facts_are_unreachable(self):
        facts = self.resolver.facts("TYPO")
        self.assertFalse(facts["reachable"])
        self.assertEqual(facts["hostname"], "TYPO")
        self.assertIsNone(facts["actual_device"])
        self.assertEqual(facts["replay_status"], "unknown_device")
        self.assertTrue(facts["errors"])

    def test_empty_command(self):
        result = self.resolver.resolve_result("D1", " \n ")
        self.assertEqual(result.status, "empty_command")
        self.assertEqual(result.raw_output, "ERROR: Empty command.")

    def test_cli_error_subtypes_are_preserved(self):
        for status in ("invalid", "incomplete", "ambiguous"):
            with self.subTest(status=status):
                result = self.resolver.resolve_result("D1", f"display {status}")
                self.assertEqual(result.status, "cli_error")
                self.assertEqual(result.parser_status, status)
                self.assertFalse(result.capture_found)
                self.assertTrue(result.error)

    def test_permission_denied_is_not_success(self):
        result = self.resolver.resolve_result("D1", "display denied")
        self.assertEqual(result.status, "permission_denied")
        self.assertEqual(result.raw_output, "Error: No permission to perform the operation")
        self.assertIsNone(result.cache_key)

    def test_missing_capture_is_not_resource_absence(self):
        for command, phrase in [
            ("display interface GigabitEthernet0/1", "interface does not exist"),
            ("display vpn-instance absent", "VPN instance does not exist"),
            ("display policy-name absent", "policy does not exist"),
            ("display absent", "resource unavailable"),
        ]:
            with self.subTest(command=command):
                result = self.resolver.resolve_result("D1", command)
                self.assertEqual(result.status, "missing_capture")
                self.assertIn(phrase, result.raw_output)
                self.assertIn("not evidence", result.error)
                self.assertEqual(result.parser_status, "valid")
                self.assertFalse(result.capture_found)

    def test_empty_capture_is_a_successful_lookup(self):
        result = self.resolver.resolve_result("D1", "display empty")
        self.assertEqual(result.status, "success")
        self.assertTrue(result.capture_found)
        self.assertEqual(result.raw_output, "<D1> display empty\n")

    def test_explicit_malformed_target_is_never_replaced(self):
        self.assertEqual(split_device("::display version", "D1"), ("", "display version"))
        self.assertEqual(split_device("D2::", "D1"), ("D2", ""))
        self.assertEqual(split_device(" D2 :: display version ", "D1"), ("D2", "display version"))
        self.assertEqual(split_device(" display version ", "D1"), ("D1", "display version"))

    def test_missing_question_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "No CTBench command captures for question 9"):
            CTBenchResolver(9, self.root)

    def test_cache_reuse_and_question_isolation(self):
        settings = {"ctbench_question": 1, "ctbench_data_root": str(self.root)}
        first = graph.get_ctbench_resolver(settings)
        self.assertIs(first, graph.get_ctbench_resolver(settings))
        second = graph.get_ctbench_resolver({**settings, "ctbench_question": 2})
        self.assertIsNot(first, second)
        self.assertIn("Q2", second.resolve("D1", "display version"))
        self.assertIn("Q1", first.resolve("D1", "display version"))

    def test_cache_data_root_and_server_source_isolation(self):
        settings = {"ctbench_question": 1, "ctbench_data_root": str(self.root)}
        first = graph.get_ctbench_resolver(settings)
        other_root = make_source(Path(self.tmp) / "b", "source-b")
        second = graph.get_ctbench_resolver({**settings, "ctbench_data_root": str(other_root)})
        self.assertIsNot(first, second)
        self.assertIn("source-b", second.resolve("D1", "display version"))
        other_server = self.root / "alternative_server.py"
        other_server.write_text(SERVER, encoding="utf-8")
        third = graph.get_ctbench_resolver({**settings, "ctbench_server_source": str(other_server)})
        self.assertIsNot(second, third)
        fourth = graph.get_ctbench_resolver(settings)
        self.assertIsNot(third, fourth)

    def test_cache_resolves_environment_changes(self):
        first = graph.get_ctbench_resolver({})
        other_root = make_source(Path(self.tmp) / "b", "source-b")
        with patch.dict(os.environ, {"CTBENCH_DATA_ROOT": str(other_root)}):
            second = graph.get_ctbench_resolver({})
        self.assertIsNot(first, second)
        self.assertIn("source-b", second.resolve("D1", "display version"))

    def test_graph_executor_preserves_failures_and_cross_device_provenance(self):
        state = self.state(["D2::display version", "TYPO::display version", "display invalid", "display denied", "display interface absent", "D1::"])
        result = self.execute(state)
        execution = result["execution_result"]
        self.assertEqual(len(execution.errors), 5)
        outputs = execution.command_outputs
        self.assertEqual([item["replay"]["status"] for item in outputs], [
            "success", "unknown_device", "cli_error", "permission_denied", "missing_capture", "empty_command",
        ])
        self.assertEqual(outputs[0]["replay"]["actual_device"], "D2")
        self.assertIsNone(outputs[1]["replay"]["actual_device"])
        self.assertIn("not proof", outputs[4]["output"])
        # Pydantic's dependency validation must not discard the new metadata.
        deps = ActionAnalyzerDependencies(
            action_plan_history=[], action_plan_remaining=state["action_plan_remaining"],
            current_step_index=0, current_step=state["current_step"], execution_result=execution,
            fault_summary=state["fault_summary"], device_facts=state["device_facts"], settings=state["settings"],
        )
        self.assertEqual(deps.execution_result.command_outputs[1]["replay"]["status"], "unknown_device")

    def test_graph_blank_hostname_does_not_fall_back_to_primary(self):
        state = self.state()
        state["device_facts"] = self.resolver.facts("")
        output = self.execute(state)["execution_result"].command_outputs[0]
        self.assertEqual(output["replay"]["status"], "unknown_device")
        self.assertEqual(output["replay"]["requested_device"], "")
        self.assertIsNone(output["replay"]["actual_device"])

    def test_graph_init_never_connects_or_substitutes_in_ctbench_mode(self):
        state = self.state()
        state["fault_summary"] = FaultSummary(hostname="TYPO")
        state["settings"]["simulation_mode"] = False
        with patch.object(graph, "get_ctbench_resolver", return_value=self.resolver), patch.object(graph, "load_network_inventory", return_value={}), patch.object(graph, "ConnectHandler", side_effect=AssertionError("must stay offline")) as connect:
            result = self.run_async(graph.run_init_deps_node(state, lambda _: None))
        connect.assert_not_called()
        self.assertEqual(result["device_facts"]["hostname"], "TYPO")
        self.assertFalse(result["device_facts"]["reachable"])

    def test_graph_json_is_structured_and_run_isolated(self):
        state = self.execute(self.state(["TYPO::display version"]))
        path = Path(self.tmp) / "run" / "workbench" / "result.json"
        summary = AsyncMock(return_value=SimpleNamespace(output=ResultSummary(root_cause="fixture only")))
        with patch.object(graph, "run_result_summary", summary), patch.object(graph, "NETMIKO_CONNECTION", None):
            self.run_async(graph.run_result_summary_node(state, lambda _: None, {"configurable": {"ctbench_result_path": str(path)}}))
        saved = json.loads(path.read_text(encoding="utf-8"))
        output = saved["action_executor_history"][0]["command_outputs"][0]
        self.assertIsInstance(saved["action_executor_history"][0], dict)
        self.assertEqual(output["replay"]["status"], "unknown_device")
        self.assertIsNone(output["replay"]["actual_device"])
        self.assertFalse((path.parent.parent / "static").exists())

    def test_graph_output_is_exclusive_and_absolute(self):
        state = self.state()
        path = Path(self.tmp) / "existing.json"
        path.write_text("old result", encoding="utf-8")
        summary = AsyncMock(return_value=SimpleNamespace(output=ResultSummary()))
        with patch.object(graph, "run_result_summary", summary), patch.object(graph, "NETMIKO_CONNECTION", None):
            with self.assertRaises(FileExistsError):
                self.run_async(graph.run_result_summary_node(state, lambda _: None, {"configurable": {"ctbench_result_path": str(path)}}))
            with self.assertRaisesRegex(ValueError, "must be absolute"):
                self.run_async(graph.run_result_summary_node(state, lambda _: None, {"configurable": {"ctbench_result_path": "relative.json"}}))
        self.assertEqual(path.read_text(encoding="utf-8"), "old result")

    def test_langgraph_injects_output_path_config(self):
        # Exercise real LangGraph RunnableConfig injection, not just a direct call.
        from langgraph.graph import END, START, StateGraph
        builder = StateGraph(graph.NetworkTroubleshootingState)
        builder.add_node("summary", graph.run_result_summary_node)
        builder.add_edge(START, "summary")
        builder.add_edge("summary", END)
        flow = builder.compile()
        path = Path(self.tmp) / "config-injected.json"
        summary = AsyncMock(return_value=SimpleNamespace(output=ResultSummary(root_cause="fixture only")))
        async def consume():
            async for _ in flow.astream(
                self.state(), {"configurable": {"ctbench_result_path": str(path)}},
                stream_mode="custom",
            ):
                pass
        with patch.object(graph, "run_result_summary", summary), patch.object(graph, "NETMIKO_CONNECTION", None):
            self.run_async(consume())
        self.assertTrue(path.is_file())


if __name__ == "__main__":
    unittest.main()
