"""Public task input; answer labels and solution annotations never cross this boundary."""
from dataclasses import dataclass
import json
from pathlib import Path
import re
from uuid import UUID


@dataclass(frozen=True, slots=True)
class CTBenchCase:
    question_number: int
    scenario_id: str
    question: str
    excluded_fault_devices: tuple[str, ...] = ()

    @classmethod
    def load(cls, path: str | Path):
        raw = json.loads(Path(path).read_text("utf-8"))
        number, scenario = raw["question_number"], str(UUID(raw["scenario_id"]))
        question = raw["question"]["text"]
        if type(number) is not int or number < 1 or type(question) is not str or not question.strip():
            raise ValueError("Invalid CTBench public question")
        # Recognizes the explicit wording in the supplied Q1. Other natural-language
        # constraints remain in the question; this is not a general policy parser.
        excluded = tuple(dict.fromkeys(re.findall(
            r"do not look for faults on device ([A-Za-z0-9_-]+)\b", question, flags=re.IGNORECASE,
        )))
        return cls(number, scenario, question, excluded)

    def task_payload(self) -> dict:
        return {"scenario_id": self.scenario_id, "task": {"id": self.question_number, "question": self.question}}

    def public_payload(self) -> dict:
        return {"question_number": self.question_number, "scenario_id": self.scenario_id,
                "question": self.question, "excluded_fault_devices": list(self.excluded_fault_devices)}
