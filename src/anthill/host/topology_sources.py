"""Apply existing evidence, archive and task authority to graph sources."""

from functools import cache
from hashlib import sha256

from anthill.contracts.errors import DomainError
from anthill.evidence.references import evidence_pin
from anthill.host.decision_sources import evidence_source
from anthill.host.resources import BudgetResource
from anthill.host.exceptions import BudgetExceeded
from anthill.topology.query import select_topology
from anthill.network.raw_outputs import MAX_CAPTURE_BYTES, MAX_WINDOW_BYTES, RawOutputError


def source_lookup(tx, case, epochs, allow_text, reserve=None):
    case_id = case.case_id
    remaining = None
    captures = {}

    @cache
    def lookup(ref):
        nonlocal remaining
        if not ref.startswith(("ev:", "span:")) or ref.startswith("span:") and not allow_text:
            return None
        try:
            evidence, row, span = evidence_source(tx, case_id, ref, epochs=epochs, verify_archive=False)
            if not span:
                if evidence.fact.get("stdout_digest") or evidence.fact.get("archive_digest"):
                    return None
                return f"{evidence.evidence_id}@{evidence_pin(evidence)}"
            if span.end_byte - span.start_byte > MAX_WINDOW_BYTES:
                return None
            raw = next(r for r in row.raw_output_refs if r.stream == span.stream)
            key = raw.digest, raw.captured_bytes
            if remaining is None:
                remaining = min(MAX_CAPTURE_BYTES, tx.budget(case_id)[1].available(BudgetResource.ARCHIVE_SCAN_BYTES))
            if key not in captures:
                if raw.captured_bytes > remaining:
                    return None
                remaining -= raw.captured_bytes
                if reserve:
                    reserve(raw.captured_bytes)
                captures[key] = tx.raw_outputs(case_id).read_capture(*key, account=lambda _: None)
            data = captures[key][span.start_byte:span.end_byte]
            if data and sha256(data).hexdigest() == span.slice_digest:
                return span.span_id
        except BudgetExceeded:
            raise
        except (DomainError, RawOutputError, KeyError):
            return None
        return None

    inventories = {row.source_ref: row.devices for row in tx.inventories(case_id)
                   if row.config_epoch and row.config_epoch == epochs.config_epoch}

    def inventory(ref, device):
        return case.task.can_read(device) and device in inventories.get(ref, ())

    def allowed(ref, basis):
        return basis == "unresolved" if ref == "task:question" else bool(lookup(ref))

    def visible(graph):
        return select_topology(graph, allowed, inventory=inventory)

    return lookup, visible
