"""Validate and format fields for the benchmark output specification."""

import re
from ipaddress import ip_address

from anthill.evidence.references import ReferenceIssue
from anthill.case.records import OutputSpec, TaskContract
from anthill.case.result_contract import FaultAnchor, ResponseAnchor


def requested_destination(task: TaskContract | None) -> str | None:
    """Use an explicitly assigned destination only when the task is unambiguous."""
    if task is None:
        return None
    assignments = re.findall(
        r"\b(?:use|and)\s+([0-9a-fA-F:.]+)\s+for\s+destination-IP\b",
        task.question,
        flags=re.IGNORECASE,
    )
    addresses = set()
    for value in assignments:
        try:
            addresses.add(str(ip_address(value)))
        except ValueError:
            return None
    return next(iter(addresses)) if len(addresses) == 1 else None


def scoring_locators(output: OutputSpec, reason: str | None) -> dict[str, str]:
    return {
        locator: label for locator, categories in output.fault_reasons_by_locator.items()
        for label in categories if reason and label.casefold() == reason.casefold()
    }


def scoring_line(anchor: FaultAnchor | ResponseAnchor, output: OutputSpec, field: str) -> str:
    """Validate and render one explicit product scoring row."""
    def issue(key: str, message: str) -> ReferenceIssue:
        return ReferenceIssue("CTBENCH", "ANSWER_FIELDS", f"{field}.{key}", "", guidance=message)

    labels = scoring_locators(output, anchor.fault_reason)
    if not labels:
        labels_note = "; ".join(
            f"{locator}: {', '.join(categories)}"
            for locator, categories in output.fault_reasons_by_locator.items()
        )
        message = "Use a listed CTBench category, not a natural-language mechanism explanation."
        if labels_note:
            message += f" Allowed categories by locator: {labels_note}."
        raise issue("fault_reason", message)
    values = {"destination-IP": anchor.destination, "fault-port": anchor.fault_port}
    fields = {"destination-IP": "destination", "fault-port": "fault_port"}
    supplied = {locator for locator, value in values.items() if value is not None}
    if not supplied and len(labels) > 1:
        raise issue("fault_reason", "For this category supply exactly one of destination and fault_port.")
    for locator in values:
        if locator in supplied and locator not in labels:
            raise issue(fields[locator], f"Omit {fields[locator]}; it does not match this category.")
    if len(supplied) > 1:
        raise issue("fault_reason", "Supply exactly one matching locator: destination or fault_port.")
    locator = next(iter(supplied or labels))
    label = labels[locator]
    value = values[locator]
    key = fields[locator]
    if not value:
        raise issue(key, f"Supply {key} for the selected CTBench category.")
    if locator == "destination-IP":
        try:
            ip_address(value)
        except ValueError as exc:
            raise issue(key, "Supply one IPv4 or IPv6 address without a prefix length.") from exc
        if "%" in value:
            raise issue(key, "Supply one destination IP without a zone identifier.")
    else:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/+-]*", value):
            raise issue(key, "Supply a single interface identifier, for example Vlanif120, without spaces.")
        if isinstance(anchor, ResponseAnchor) and anchor.kind == "CONFIGURATION":
            interface = re.fullmatch(r"interface[ \t]+(\S+)", anchor.object, re.IGNORECASE)
            if interface and value.casefold() != interface[1].casefold():
                raise issue(key, "Use the same interface identifier as the configuration object.")
    for field_name, token in (("device", anchor.device), (key, value)):
        if not token.isascii() or any(
            c == ";" or c.isspace() or not c.isprintable() for c in token
        ):
            raise issue(field_name, "Supply one printable ASCII field with no delimiter or whitespace.")
    return (output.delimiter or ";").join((anchor.device, value, label))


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
