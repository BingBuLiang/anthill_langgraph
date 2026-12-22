r"""Offline regression tests for final-only CTBench scoring and CLI file binding.

Run from the project root:
    .venv\Scripts\python.exe -B -m unittest discover -s tests -p test_ctbench_scoring.py -v
No model/provider, SSH or replay-server requests are made.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
import run_ctbench_q1 as cli
from ctbench_scoring import MissingFinalResult, SCORING_POLICY, extract_final_answers, score_answers

CORRECT = "Lab_Node_A;Ethernet42;example IP mismatch"
WRONG = "Lab_Node_A;Ethernet7;shutdown"
NEGATIVE_CATEGORY = "global example feature not enabled"
VOCAB = ["example IP mismatch", "shutdown", NEGATIVE_CATEGORY, "security policy rule does not permit the corresponding user"]


def payload(root: str, **other):
    return {"result_summary": {"root_cause": root}, **other}


def dump(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


class FinalAnswerTests(unittest.TestCase):
    def extract(self, text):
        return extract_final_answers(payload(text), VOCAB)

    def test_exact_final_answer(self):
        self.assertEqual(self.extract(CORRECT)["predicted"], [CORRECT])

    def test_multiple_asserted_faults_and_duplicates(self):
        self.assertEqual(self.extract(f"{CORRECT}\n{WRONG}\n{CORRECT}")["predicted"], [CORRECT, WRONG])

    def test_markdown_and_sentence_punctuation_are_only_wrappers(self):
        text = f"Final answer:\n```text\n- `{CORRECT}`.\n```"
        self.assertEqual(self.extract(text)["predicted"], [CORRECT])

    def test_observed_baseline_labels(self):
        self.assertEqual(self.extract(f"Earlier explanatory prose. In CTBench fault-localization format: {WRONG}")["predicted"], [WRONG])
        text = f"In CTBench terms: {CORRECT}. CTBench answer line: {WRONG}"
        self.assertEqual(self.extract(text)["predicted"], [WRONG])

    def test_only_last_explicit_final_block(self):
        self.assertEqual(self.extract(f"Final answer: {CORRECT}\nFinal answer: {WRONG}")["predicted"], [WRONG])

    def test_history_and_question_are_not_candidates(self):
        result = payload("Insufficient evidence.", fault_summary=CORRECT, action_plan_history=[CORRECT], action_executor_history=[CORRECT], alert_raw_data=CORRECT)
        extracted = extract_final_answers(result, VOCAB)
        self.assertEqual(extracted["predicted"], [])
        self.assertEqual(score_answers(extracted["predicted"], [CORRECT])["f1"], 0)

    def test_final_retraction_overrides_history(self):
        result = payload(WRONG, action_executor_history=[CORRECT])
        self.assertEqual(extract_final_answers(result, VOCAB)["predicted"], [WRONG])

    def test_other_summary_fields_are_not_final_diagnoses(self):
        result = payload(WRONG)
        result["result_summary"].update(key_findings=[CORRECT], fault_recap=CORRECT, recommended_next_steps=[CORRECT])
        self.assertEqual(extract_final_answers(result, VOCAB)["predicted"], [WRONG])

    def test_negation_never_becomes_vocabulary_hit(self):
        for cause in ("not an example IP mismatch", "no example IP mismatch", "example IP mismatch ruled out", "possible example IP mismatch", "suspected example IP mismatch"):
            with self.subTest(cause=cause):
                result = self.extract(f"Lab_Node_A;Ethernet42;{cause}")
                self.assertEqual(result["predicted"], [])
                self.assertEqual(result["rejected"][0]["reason"], "negated_or_speculative_cause")

    def test_canonical_negative_category_not_misclassified(self):
        answer = f"Lab_Node_A;Ethernet42;{NEGATIVE_CATEGORY}"
        self.assertEqual(self.extract(answer)["predicted"], [answer])

    def test_candidates_historical_and_prose_blocks_fail_closed(self):
        for text in (f"Candidates:\n{CORRECT}", f"Earlier answer:\n{CORRECT}", f"Not final answer: {CORRECT}", f"Possible final answer: {CORRECT}", f"For example: {CORRECT}", f"{CORRECT}\nThis candidate is not confirmed.", f"Final answer: {CORRECT}\nHowever, this was ruled out."):
            with self.subTest(text=text):
                self.assertEqual(self.extract(text)["predicted"], [])

    def test_annotated_cause_not_trimmed_to_correct_category(self):
        self.assertEqual(self.extract(f"{CORRECT} (alternatively shutdown)")["predicted"], [])

    def test_no_case_repair(self):
        for line in (CORRECT.replace("Lab_Node_A", "LAB_NODE_A"), CORRECT.replace("IP", "ip")):
            with self.subTest(line=line):
                self.assertEqual(self.extract(line)["predicted"], [line])
                self.assertEqual(score_answers([line], [CORRECT])["f1"], 0)

    def test_no_internal_whitespace_repair(self):
        for line in (CORRECT.replace(";", "; ", 1), CORRECT.replace(";", " ;", 1), CORRECT.replace("example IP", "example  IP")):
            with self.subTest(line=line):
                self.assertNotIn(CORRECT, self.extract(line)["predicted"])

    def test_literal_unknown_asserted_cause_is_scored_as_wrong(self):
        answer = "Lab_Node_A;Ethernet42;different misconfiguration"
        self.assertEqual(self.extract(answer)["predicted"], [answer])
        self.assertEqual(score_answers([answer], [CORRECT])["extra_lines"], [answer])

    def test_missing_or_incomplete_summary_is_error(self):
        for value in ({}, {"result_summary": None}, {"result_summary": {}}, {"result_summary": {"root_cause": [CORRECT]}}):
            with self.subTest(value=value):
                with self.assertRaises(MissingFinalResult):
                    extract_final_answers(value, VOCAB)

    def test_empty_final_root_cause_is_no_answer(self):
        self.assertEqual(self.extract("")["status"], "no_answer")

    def test_policy_explicitly_not_claimed_official(self):
        self.assertFalse(SCORING_POLICY["official_scorer_parity_verified"])
        self.assertTrue(SCORING_POLICY["case_sensitive"])
        self.assertFalse(SCORING_POLICY["model_formatter_used"])

    def test_score_is_sorted_set_based_and_penalizes_extra_assertions(self):
        score = score_answers([WRONG, CORRECT, CORRECT], [CORRECT])
        self.assertEqual(score["predicted_faults"], sorted([WRONG, CORRECT]))
        self.assertEqual(score["precision"], 0.5)
        self.assertEqual(score["recall"], 1)
        self.assertAlmostEqual(score["f1"], 2 / 3)


class EntryPointTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="adapt_ctbench_scoring_")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.question = self.root / "question.json"
        dump(self.question, {"question": {"text": "Causes: (1) example IP mismatch; (2) shutdown; (3) " + NEGATIVE_CATEGORY + ". If multiple, output each."}, "standard_answer": {"raw": CORRECT}})
        self.out = self.root / "outputs"

    def args(self, result=None):
        values = ["--question-json", str(self.question), "--out", str(self.out), "--data-root", str(self.root / "no_replay"), "--server-source", str(self.root / "no_server.py")]
        if result is not None:
            values.extend(["--result-json", str(result)])
        return cli.parse_args(values)

    def invoke(self, args):
        with contextlib.redirect_stdout(io.StringIO()):
            return asyncio.run(cli.run(args))

    def test_vocab_excludes_sentence_after_last_category(self):
        self.assertIn(NEGATIVE_CATEGORY, cli.load_root_cause_vocab(str(self.question)))

    def test_rescore_does_not_construct_resolver_or_import_graph(self):
        source = self.root / "saved.json"
        dump(source, payload(WRONG, action_executor_history=[CORRECT]))
        before = source.read_bytes()
        with patch("ctbench_driver.CTBenchResolver", side_effect=AssertionError("Replay construction forbidden")):
            self.assertEqual(self.invoke(self.args(source)), 0)
        reports = list(self.out.glob("*/CTBench_score_q1.json"))
        self.assertEqual(len(reports), 1)
        report = json.loads(reports[0].read_text(encoding="utf-8"))
        self.assertEqual(report["score"]["predicted_faults"], [WRONG])
        self.assertEqual(report["score"]["f1"], 0)
        self.assertEqual(report["result_payload"], str(source.resolve()))
        self.assertEqual(source.read_bytes(), before)

    def test_rescore_outputs_never_overwrite_previous_invocation(self):
        source = self.root / "saved.json"
        dump(source, payload(CORRECT))
        self.assertEqual(self.invoke(self.args(source)), 0)
        report = next(self.out.glob("*/CTBench_score_q1.json"))
        before = report.read_bytes()
        self.assertEqual(self.invoke(self.args(source)), 0)
        self.assertEqual(len(list(self.out.glob("*/CTBench_score_q1.json"))), 2)
        self.assertEqual(report.read_bytes(), before)

    def test_missing_input_does_not_fall_back_to_any_old_result(self):
        stale = self.out / "workbench" / "results_old.json"
        dump(stale, payload(CORRECT))
        before = stale.read_bytes()
        self.assertEqual(self.invoke(self.args(self.root / "missing.json")), 3)
        self.assertFalse(list(self.out.glob("*/CTBench_score_q1.json")))
        self.assertEqual(stale.read_bytes(), before)

    def test_incomplete_result_is_not_scored(self):
        source = self.root / "incomplete.json"
        dump(source, {"fault_summary": CORRECT})
        self.assertEqual(self.invoke(self.args(source)), 3)
        self.assertFalse(self.out.exists())

    def run_fake_graph(self, write_payload):
        captured = {}
        async def astream(initial_state, config, stream_mode):
            captured.update(initial_state=initial_state, config=config, stream_mode=stream_mode)
            if write_payload is not None:
                dump(Path(config["configurable"]["ctbench_result_path"]), write_payload)
            # The real graph clears final data in its state. File binding must
            # work even with cleared states, and must not reconstruct old ones.
            yield {"fault_summary": CORRECT, "result_summary": None}
            yield {"fault_summary": None, "result_summary": None}
        graph = SimpleNamespace(load_settings=lambda _: {"keep_setting": "unchanged"}, agentic_flow=SimpleNamespace(astream=astream))
        prompts = SimpleNamespace(build_golden_rules=lambda _: "same golden rules", build_custom_instructions=lambda _: "same custom instructions")
        resolver = SimpleNamespace(devices={"Lab_Node_A"})
        with patch.dict(sys.modules, {"graph": graph, "ctbench_prompts": prompts}), patch("ctbench_driver.CTBenchResolver", return_value=resolver):
            code = self.invoke(self.args())
        return code, captured

    def test_graph_run_uses_exact_new_path_and_unchanged_model_settings(self):
        stale = self.out / "workbench" / "results_old.json"
        dump(stale, payload(CORRECT))
        before = stale.read_bytes()
        code, captured = self.run_fake_graph(payload(WRONG))
        self.assertEqual(code, 0)
        self.assertEqual(stale.read_bytes(), before)
        bound = Path(captured["config"]["configurable"]["ctbench_result_path"])
        self.assertNotEqual(bound, stale)
        self.assertTrue(bound.is_relative_to(self.out))
        self.assertEqual(bound.name, "results.json")
        self.assertEqual(captured["initial_state"]["settings"]["max_steps"], 8)
        self.assertFalse(captured["initial_state"]["settings"]["adaptive_mode"])
        self.assertNotIn("ctbench_result_path", captured["initial_state"]["settings"])
        self.assertNotIn(CORRECT, json.dumps(captured["initial_state"]))
        self.assertEqual(captured["config"]["recursion_limit"], 50)
        report = json.loads(next(self.out.glob("*/CTBench_score_q1.json")).read_text())
        self.assertEqual(report["result_payload"], str(bound))
        self.assertEqual(report["score"]["predicted_faults"], [WRONG])

    def test_graph_without_final_file_rejects_stale_and_intermediate_state(self):
        stale = self.out / "workbench" / "results_old.json"
        dump(stale, payload(CORRECT))
        before = stale.read_bytes()
        code, _ = self.run_fake_graph(None)
        self.assertEqual(code, 3)
        self.assertEqual(stale.read_bytes(), before)
        self.assertFalse(list(self.out.glob("*/CTBench_score_q1.json")))
        self.assertFalse(list(self.out.glob("*/workbench/results_ctbench_fallback.json")))

    def test_graph_with_incomplete_file_is_not_scored(self):
        code, _ = self.run_fake_graph({"fault_summary": CORRECT})
        self.assertEqual(code, 3)
        self.assertFalse(list(self.out.glob("*/CTBench_score_q1.json")))

    def test_native_cli_entrypoint_is_offline_without_model_or_replay_imports(self):
        source = self.root / "saved.json"
        dump(source, payload("Insufficient evidence.", action_executor_history=[CORRECT]))
        # Execute the real __main__ path. Imports that could construct agents or
        # load replay are prohibited, and any attempted TCP connect fails.
        wrapper = r'''
import asyncio, importlib.abc, runpy, socket, sys
# Windows uses loopback to create its internal socketpair. Prepare it BEFORE
# the guard; all connects during the actual CLI execution remain prohibited.
prepared_loop = asyncio.new_event_loop()
asyncio.events.new_event_loop = lambda: prepared_loop
class DenyModels(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'graph', 'agents', 'pydantic_ai', 'ctbench_prompts', 'ctbench_simulator'}:
            raise AssertionError('Forbidden import: ' + fullname)
sys.meta_path.insert(0, DenyModels())
def no_network(*args, **kwargs):
    raise AssertionError('Network access forbidden in offline scoring')
socket.create_connection = no_network
socket.socket.connect = no_network
socket.socket.connect_ex = no_network
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
'''
        proc = subprocess.run([sys.executable, "-B", "-c", wrapper, str(BASE / "run_ctbench_q1.py"), "--result-json", str(source), "--question-json", str(self.question), "--data-root", str(self.root / "missing"), "--server-source", str(self.root / "missing.py"), "--out", str(self.out)], cwd=BASE, capture_output=True, text=True, timeout=30, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(next(self.out.glob("*/CTBench_score_q1.json")).read_text())
        self.assertEqual(report["score"]["predicted_faults"], [])
        self.assertEqual(report["score"]["f1"], 0)
        self.assertFalse(report["scoring_policy"]["model_formatter_used"])

    def test_dry_run_reports_missing_capture_without_calling_it_ok(self):
        args = self.args()
        args.dry_run = True
        args.primary_device = "Lab_Node_A"
        result = SimpleNamespace(status="missing_capture", capture_found=False, raw_output="Replay unavailable")
        resolver = SimpleNamespace(devices={"Lab_Node_A"}, resolve_result=lambda *args: result)
        stdout = io.StringIO()
        with patch("ctbench_driver.CTBenchResolver", return_value=resolver), contextlib.redirect_stdout(stdout):
            self.assertEqual(asyncio.run(cli.run(args)), 0)
        self.assertIn("missing_capture", stdout.getvalue())
        self.assertIn("capture_found=False", stdout.getvalue())
        self.assertNotIn("OK ", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
