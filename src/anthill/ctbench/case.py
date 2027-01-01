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
        # Recognizes explicit exclusion wording. Other natural-language
        # constraints remain in the question; this is not a general policy parser.
        excluded = tuple(dict.fromkeys(re.findall(
            r"do not look for faults on device ([A-Za-z0-9_-]+)\b", question, flags=re.IGNORECASE,
        )))
        return cls(number, scenario, question, excluded)

    def public_payload(self) -> dict:
        return {"question_number": self.question_number, "scenario_id": self.scenario_id,
                "question": self.question, "excluded_fault_devices": list(self.excluded_fault_devices)}


def diagnosis_brief(question: str) -> dict:
    """Separate the public template for display only. Never guess a problem boundary."""
    lines = question.splitlines()
    if not lines or not lines[0].startswith(
        "The question involves two major fault categories: route faults and port faults. "
        "Output format requirements:"
    ):
        return {}
    categories = {}
    output = [lines[0]]
    multiple_rule = None
    for index, family in enumerate(("Route", "Port"), 1):
        if len(lines) <= index or not lines[index].startswith(f"{family} fault output format:"):
            return {}
        fields, _, reasons = lines[index].partition(" Fault root causes include: ")
        labels, _, multiple = reasons.partition(". If multiple fault root causes exist, ")
        if not labels.startswith("(1) ") or not multiple:
            return {}
        categories[family] = labels
        output.append(fields)
        if multiple_rule and multiple_rule != multiple:
            return {}
        multiple_rule = multiple
    output.append("If multiple fault root causes exist, " + multiple_rule)

    # Only consume complete example rows. Any ambiguous extra section keeps the raw question.
    specificity = "Be sure to provide the most specific fault root cause."
    if len(lines) < 5 or not lines[3].startswith(specificity):
        return {}
    restriction = lines[3].removeprefix(specificity)
    output.append(specificity)
    pos = 4
    for family in categories:
        if lines[pos:pos + 1] != [f"{family} fault examples:"]:
            return {}
        output.append(lines[pos])
        pos += 1
        start = pos
        while pos < len(lines) and re.fullmatch(r"[^;\s]+;[^;\s]+;[^;]+", lines[pos]):
            output.append(lines[pos])
            pos += 1
        if pos == start:
            return {}
    if len(lines) != pos + 1 or ";" in lines[pos]:
        return {}
    problem, _, constraint = lines[pos].partition("Constraint:")
    if not problem.strip() or ("Constraint:" in lines[pos] and not constraint.strip()):
        return {}
    return dict(
        question=problem.strip(),
        constraints=[s.strip() for s in (constraint, restriction) if s.strip()],
        root_cause_categories=categories,
        output_requirements="\n".join(output),
    )
