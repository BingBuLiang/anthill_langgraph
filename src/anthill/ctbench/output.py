"""Validate and format fields for the benchmark output specification."""

from __future__ import annotations

import re
from ipaddress import ip_address
from typing import TYPE_CHECKING

from anthill.case.records import OutputSpec
from anthill.contracts.references import ReferenceIssue

if TYPE_CHECKING:
    from anthill.case.result import FaultLocation, TaskOutputSelection


def scoring_locators(output: OutputSpec, reason: str | None) -> dict[str, str]:
    return {
        locator: label for locator, categories in output.adapter_options.items()
        for label in categories if reason and label.casefold() == reason.casefold()
    }


def scoring_line(
    location: FaultLocation, selection: TaskOutputSelection, output: OutputSpec, field: str,
) -> str:
    """Validate one explicitly selected CTBench row; never interpret its fault object."""
    errors = _line_errors(location, selection, output, field)
    if errors:
        raise _output_issue(errors)
    locator = "destination-IP" if selection.destination is not None else "fault-port"
    label = scoring_locators(output, selection.fault_reason)[locator]
    return (output.delimiter or ";").join((location.device, selection.destination or selection.fault_port, label))


def _output_issue(errors):
    first = errors[0]
    return ReferenceIssue("CTBENCH", "ANSWER_FIELDS", first["path"], "",
                          guidance=first["message"], details={"output_errors": errors})


def _line_errors(location, selection, output, field):
    errors = []

    def issue(key, message):
        errors.append({"path": f"{field}.{key}" if key else field, "message": message})

    labels = scoring_locators(output, selection.fault_reason)
    delimiter = output.delimiter or ";"
    values = {"destination-IP": selection.destination, "fault-port": selection.fault_port}
    fields = {"destination-IP": "destination", "fault-port": "fault_port"}
    supplied = [locator for locator, value in values.items() if value is not None]
    if not labels:
        labels_note = "; ".join(
            f"{locator}: {', '.join(categories)}"
            for locator, categories in output.adapter_options.items()
        )
        message = "Use a listed CTBench category, not a natural-language mechanism explanation."
        if labels_note:
            message += f" Allowed categories by locator: {labels_note}."
        issue("fault_reason", message)
    elif len(labels) > 1:
        if not supplied:
            issue("", "Provide exactly one of destination (route fault) or fault_port (port fault).")
        elif len(supplied) > 1:
            for key in fields.values():
                issue(key, "Keep exactly one of destination (route fault) or fault_port (port fault).")
    else:
        required = next(iter(labels))
        for locator in supplied:
            if locator != required:
                issue(fields[locator], f"Omit {fields[locator]}. This category requires {fields[required]}.")
        if required not in supplied:
            issue(fields[required], f"Supply {fields[required]} for the selected CTBench category.")

    for locator in supplied:
        key, value = fields[locator], values[locator]
        if locator == "destination-IP":
            try:
                ip_address(value)
            except ValueError:
                issue(key, "Supply one IPv4 or IPv6 address without a prefix length.")
                continue
            if "%" in value:
                issue(key, "Supply one destination IP without a zone identifier.")
                continue
        elif not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/+-]*", value):
            issue(key, "Supply a single observed interface identifier without spaces.")
            continue
        if delimiter in value or ";" in value:
            issue(key, "Supply one printable ASCII field with no delimiter or whitespace.")

    device = location.device
    if not device:
        issue("location_index", "Select a fault location with a uniquely resolved device.")
    elif not device.isascii() or delimiter in device or any(
        c == ";" or c.isspace() or not c.isprintable() for c in device
    ):
        issue("location_index", "Supply one printable ASCII field with no delimiter or whitespace.")
    if len(supplied) == 1 and supplied[0] in labels:
        label = labels[supplied[0]]
        if not label.isascii() or not label.isprintable() or delimiter in label or ";" in label:
            issue("fault_reason", "The configured category cannot be encoded as one CTBench field.")
    return errors


def scoring_fields(text: str) -> tuple[list[tuple[str, ...]], str | None]:
    """Read an explicit list of benchmark fields in the requested order."""
    field_sets: list[tuple[str, ...]] = []
    delimiter: str | None = None
    # Natural-language format labels can contain spaces; do not mistake fragments
    # such as "node;destination" for the complete requested field list.
    labels = {
        "fault node": "fault-node", "destination ip": "destination-IP",
        "fault port": "fault-port", "fault root cause": "fault-reason",
    }
    for match in re.finditer(r"output format\s*:\s*([^\n.]+)", text, re.IGNORECASE):
        parts = [part.strip().casefold() for part in match.group(1).split(";")]
        if len(parts) >= 2 and all(part in labels for part in parts):
            fields = tuple(labels[part] for part in parts)
            if fields not in field_sets:
                field_sets.append(fields)
                delimiter = ";"
    return field_sets, delimiter


def _closed_reason_set(text: str) -> tuple[tuple[str, ...], str | None]:
    r"""抽取用户给出的原因闭集。

    没有闭集时返回空元组并给出说明：系统不得为了满足输出格式而编造类别。
    """
    match = re.search(r"categories?\s*[:：]\s*([^.;。；]+)", text, re.IGNORECASE)
    if match is None:
        match = re.search(
            r"fault[-\s]?reasons?[^.;。；]*?[:：]\s*([^.;。；]+)", text, re.IGNORECASE
        )
    if match is not None:
        items: list[str] = []
        for raw in re.split(r"[,，、/]", match.group(1)):
            item = re.sub(r"^(?:or|and)\s+", "", raw.strip(), flags=re.IGNORECASE)
            item = item.strip().strip(".;。；")
            if item and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", item):
                items.append(item)
        if items:
            return tuple(items), None
    if re.search(
        r"permitted categories|allowed categories|允许的类别", text, re.IGNORECASE
    ):
        return (), (
            "fault reasons are restricted to permitted categories, but no closed set was "
            "listed; output_spec.allowed_fault_reasons stays empty and the presenter must "
            "not invent a category"
        )
    return (), None


def validate_outputs(locations, selections, output):
    if not selections:
        raise ReferenceIssue("CTBENCH", "ANSWER_FIELDS", "output_selections", "",
                             guidance="No output rows provided. Add outputs for the faults to report. "
                                      "Each row needs fault_reason and exactly one applicable field "
                                      "(destination or fault_port). Keep supported fault locations.")
    errors = []
    for index, item in enumerate(selections):
        errors.extend(_line_errors(locations[item.location_index], item, output, f"output_selections[{index}]"))
    if errors:
        raise _output_issue(errors)


def _reason_labels(question: str, family: str) -> dict[str, str]:
    section = re.search(
        rf"^{family} fault output format:[^\n]*?Fault root causes include: (.*?)\. If multiple",
        question, flags=re.MULTILINE,
    )
    if section is None:
        raise ValueError(
            f"CTBench question is missing the public {family.lower()} fault categories"
        )
    labels = [item.strip(" ;") for item in re.split(r"\(\d+\)", section[1]) if item.strip(" ;")]
    return {label.casefold(): label for label in labels}


def benchmark_output(question: str) -> OutputSpec:
    return OutputSpec(
        format="LINE_RECORDS", delimiter=";", one_fault_per_line=True,
        fields=("fault-node", "destination-IP", "fault-reason"),
        alternate_field_sets=(("fault-node", "fault-port", "fault-reason"),),
        adapter_options={
            "destination-IP": tuple(_reason_labels(question, "Route").values()),
            "fault-port": tuple(_reason_labels(question, "Port").values()),
        },
    )
