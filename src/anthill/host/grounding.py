"""Instance-local proof of original content, separate from reference admission."""

from functools import cache

from anthill.contracts.errors import DomainError
from anthill.contracts.references import ReferenceIssue
from anthill.context.material_ranges import Ranges, Source, Span
from anthill.evidence.sources import evidence_coordinates


def content_receipt(tx, case_id, actor):
    """Bind to the action transaction. Call only for currently validated Evidence."""

    @cache
    def inputs():
        # working_set_facts imports dispatch, which also loads tool admission.
        from anthill.context.working_set_facts import Indeterminate, read_attempts

        try:
            attempts = read_attempts(tx, case_id, actor)
        except (Indeterminate, DomainError, AttributeError, KeyError, ValueError):
            return ()
        return tuple(
            (a.turn, a.actual)
            for a in attempts if a.completed and a.scope == (case_id, actor)
        )

    @cache
    def positions():
        turns, saves = {}, {}
        for seq, row in tx.actor_events(case_id, actor, kinds=("response", "result_proposed")):
            if row["kind"] == "response":
                turns[row["turn"]] = seq
            else:
                saves[row["ref"]] = seq
        return turns, saves

    @cache
    def received(ref, result_ref=None):
        try:
            source, evidence, raw, start, end = evidence_coordinates(tx, case_id, ref)
            required = Ranges((Span(Source(case_id, source.observation_id, raw.digest,
                                           evidence.stream), start, end),))
        except (DomainError, KeyError, ValueError):
            return None
        delivered = Ranges()
        for turn, actual in inputs():
            if result_ref:
                turns, saves = positions()
                if turn not in turns or result_ref not in saves or turns[turn] >= saves[result_ref]:
                    continue
            delivered = delivered | actual
            if delivered.covers(required):
                return turn
        return None

    return received


def received_content(tx, case_id, actor):
    receipt = content_receipt(tx, case_id, actor)
    return lambda ref, result_ref=None: receipt(ref, result_ref) is not None


def require_content(received, refs, field=None, *, result_ref=None):
    """Accept a ref-to-field mapping or a group of refs sharing one field."""
    missing = [ref for ref in dict.fromkeys(refs) if not received(ref, result_ref)]
    if missing:
        if field is None:
            field = refs[missing[0]]
        guidance = (
            "Obtain missing full spans via read_evidence "
            "or read_observation in a model input. Do not re-register or reread complete spans. "
        )
        if result_ref:
            guidance += "Coverage was missing at save time. Use save_diagnosis for a new Result. "
        raise ReferenceIssue(
            "EVIDENCE", "CONTENT_REQUIRED", field, missing[0],
            guidance=guidance + "Missing: " + ", ".join(missing),
            details={"referenceable": received(missing[0])},
        )
