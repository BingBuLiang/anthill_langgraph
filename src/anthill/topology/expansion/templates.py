"""Run packaged NTC templates without losing the CLI line that emitted each row."""

from importlib.resources import files

import textfsm

from .inputs import CliOutput


def records(output: CliOutput, template: str):
    path = files("ntc_templates").joinpath("templates", template + ".textfsm")
    with path.open(encoding="utf-8") as stream:
        parser = textfsm.TextFSM(stream)
    emitted = 0
    for n, line in enumerate(output.text.splitlines(), 1):
        try:
            rows = parser.ParseText(line, eof=False)
        except textfsm.TextFSMError as exc:
            raise ValueError(f"Unsupported row at {output.observation_id}:{n}") from exc
        for values in rows[emitted:]:
            yield dict(zip(parser.header, values, strict=True)), (output.observation_id, n)
        emitted = len(rows)
