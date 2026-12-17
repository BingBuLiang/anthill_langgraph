import unittest

from ctbench_prompts import build_custom_instructions, build_golden_rules


class TestCTBenchPrompts(unittest.TestCase):
    def test_case_configuration_does_not_change_model_instructions(self):
        base = {"question": 7, "primary_device": "Synthetic-A"}
        alternate = {"question": 99, "primary_device": "Synthetic-B",
                     "standard_answer": "Never send this field"}
        self.assertEqual(build_golden_rules(base), build_golden_rules(alternate))
        self.assertEqual(build_custom_instructions(base), build_custom_instructions(alternate))
