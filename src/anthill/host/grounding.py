"""Instance-local proof of original content, separate from reference admission."""

from functools import cache

from anthill.context.material_ranges import Ranges, Source, Span
from anthill.contracts.references import ReferenceIssue


def received_content(tx, case_id, actor):
    """Bind to the action transaction. Call only for currently validated Evidence."""

    @cache
    def inputs():
        # working_set_facts imports dispatch, which also loads tool admission.
        from anthill.context.working_set_facts import Indeterminate, read_attempts

        try:
            attempts = read_attempts(tx, case_id, actor)
        except Indeterminate:
            return ()
        return tuple(
            (a.turn, Ranges(span for pin, span in a.references
                            if pin.startswith(("E", "window:"))))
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
        evidence = tx.span(case_id, ref)
        source = Source(case_id, evidence.observation_id, evidence.blob_digest, evidence.stream)
        required = Ranges([Span(source, evidence.start_byte, evidence.end_byte)])
        for turn, visible in inputs():
            if result_ref:
                turns, saves = positions()
                if turns[turn] >= saves[result_ref]:
                    break
            if visible.covers(required):
                return True
        return False

    return received


def require_content(received, refs, field=None, *, result_ref=None):
    """Accept a ref-to-field mapping or a group of refs sharing one field."""
    missing = [ref for ref in dict.fromkeys(refs) if not received(ref, result_ref)]
    if missing:
        if field is None:
            field = refs[missing[0]]
        guidance = (
            "These IDs are referenceable. Obtain missing full spans via inspect_evidence "
            "or read_observation in a model input. Do not re-register or reread complete spans. "
        )
        if result_ref:
            guidance += "Coverage was missing at save time. Use save_diagnosis for a new Result. "
        raise ReferenceIssue(
            "EVIDENCE", "CONTENT_REQUIRED", field, missing[0],
            guidance=guidance + "Missing: " + ", ".join(missing),
            details={"referenceable": True},
        )
