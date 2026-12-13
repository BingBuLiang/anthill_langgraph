"""Commit and privately record each actual structural assertion before aggregate delivery."""

from collections.abc import Callable
from sqlite3 import Error as SQLiteError

from pydantic import JsonValue, ValidationError

from anthill.agents.scoping.native_tools import assertion_rejection, invalid_assertion
from anthill.contracts.errors import BudgetExceeded, ContractViolation, PermissionDenied
from anthill.contracts.topology_update import (
    ScopingStructuralAssertions, StructuralAssertion, StructuralAssertionOutcome,
    structural_assertion_result, validate_structural_assertion,
)
from anthill.evidence.references import ReferenceIssue
from anthill.host.exceptions import ModelCallFailed
from anthill.host.structured import ModelDelivery
from anthill.topology.structural_assertions import independent_assertion_parts
from anthill.workbench.scoping import annotate_structural_source


def execute_structural_batch(
    turn: ScopingStructuralAssertions, *, invocation: str, tool_id: str, delivery: ModelDelivery,
    submit_item: Callable[[StructuralAssertion, int], dict[str, JsonValue]],
    time_left: Callable[[], float], check_retry: Callable[[], None],
    record: Callable[..., dict], audit: Callable[[str, dict[str, JsonValue]], None],
) -> dict[str, JsonValue] | str:
    """Return the bounded aggregate or a fatal stop reason, never a fabricated result."""
    count = len(turn.assertions)
    outcomes: list[StructuralAssertionOutcome] = []
    hard_stop = None
    stopped_item: str | None = None
    for index, raw_item in enumerate(turn.assertions):
        try:
            if time_left() <= 0:
                raise ContractViolation("SCOPING_DEADLINE")
            check_retry()
        except (ContractViolation, PermissionDenied, BudgetExceeded, SQLiteError, OSError):
            hard_stop = "SCOPING_ASSERTION_CONTEXT_FAILED"
            stopped_item = "NOT_EXECUTED"
            break
        basis_index = None
        try:
            if (delivery.resolve_material and isinstance(raw_item, dict)
                    and isinstance(raw_basis := raw_item.get("basis_refs"), list)):
                resolved_basis = []
                for basis_index, ref in enumerate(raw_basis):
                    resolved = delivery.resolve_material({"basis_refs": [ref]})
                    resolved_basis.append(resolved["basis_refs"][0])
                raw_item = {**raw_item, "basis_refs": resolved_basis}
            item = validate_structural_assertion(raw_item)
        except ModelCallFailed as exc:
            result = StructuralAssertionOutcome(
                index=index, outcome="INVALID_ARGUMENTS", code=exc.code,
                field_path=f"basis_refs[{basis_index}]" if basis_index is not None else "basis_refs",
                detail=exc.detail[0]["message"],
            )
        except ValueError as exc:
            result = invalid_assertion(index, exc)
        else:
            try:
                # The pass registers committed refs before this separate
                # private record append. The SQLite commit is authoritative.
                actual = submit_item(item, index)
                annotate_structural_source(
                    actual, item.basis_refs, resolve_material=delivery.resolve_material,
                    rendered_workbench=delivery.rendered_workbench,
                )
                try:
                    result = StructuralAssertionOutcome.model_validate({"index": index, **actual})
                except (ValidationError, ValueError):
                    # A private/result encoding failure is not a database
                    # failure: the safe txn record may show a real write.
                    hard_stop = "SCOPING_INTERACTION_RECORD_FAILED"
                    audit("scoping_assertion_record_gap", {
                        "invocation": invocation, "tool_call_id": tool_id,
                        "item_index": index, "unexecuted_from": index + 1,
                    })
                    break
            except (ReferenceIssue, PermissionDenied, ContractViolation, BudgetExceeded) as exc:
                safe_code = str(exc).partition(" at ")[0].partition(":")[0]
                if (
                    isinstance(exc, BudgetExceeded)
                    or any(part in safe_code for part in (
                        "CONTEXT_CHANGED", "REVISION_CONFLICT", "EPOCH_CHANGED",
                        "SOURCE_CHANGED", "SCOPE_CHANGED", "EVIDENCE_CHANGED",
                        "ARCHIVE_CHANGED", "ARCHIVE_FAILED", "AUTHORITY_CHANGED", "RAW_POLICY_CHANGED",
                        "DEADLINE", "STORE_UNAVAILABLE",
                    ))
                ):
                    hard_stop = "SCOPING_ASSERTION_CONTEXT_FAILED"
                    stopped_item = "SYSTEM_FAILURE"
                    break
                result = assertion_rejection(index, safe_code)
            except (SQLiteError, OSError):
                hard_stop = "SCOPING_ASSERTION_COMMIT_FAILED"
                stopped_item = "SYSTEM_FAILURE"
                break
        if record(
            "structure_item_outcome",
            {"result": result.model_dump(mode="json", exclude_none=True)},
            invocation, item_index=index, tool_call_id=tool_id,
        ).get("status") != "SAVED":
            hard_stop = "SCOPING_INTERACTION_RECORD_FAILED"
            audit("scoping_assertion_record_gap", {
                "invocation": invocation, "tool_call_id": tool_id, "item_index": index,
                "outcome": result.outcome, "unexecuted_from": index + 1,
            })
            break
        outcomes.append(result)
    if hard_stop:
        # The current item may have committed before a recording error.
        # Its transaction index records that fact; never fabricate a
        # native result (or a claim that the whole tool rolled back).
        if stopped_item is not None:
            for suffix in range(index, count):
                stopped = StructuralAssertionOutcome(
                    index=suffix,
                    outcome=stopped_item if suffix == index else "NOT_EXECUTED",
                    code=hard_stop,
                )
                if record(
                    "structure_item_outcome",
                    {"result": stopped.model_dump(mode="json", exclude_none=True)},
                    invocation, item_index=suffix, tool_call_id=tool_id,
                ).get("status") != "SAVED":
                    hard_stop = "SCOPING_INTERACTION_RECORD_FAILED"
                    break
        audit("scoping_tool_result", {
            "invocation": invocation, "tool_call_id": tool_id,
            "status": "STOPPED", "code": hard_stop, "recorded_items": len(outcomes),
            "stopped_item_index": index,
            "unexecuted_from": index if stopped_item == "NOT_EXECUTED" else index + 1,
        })
        return hard_stop
    passed = sum(row.outcome in {"WRITTEN", "ALREADY_EXISTS"} for row in outcomes)
    status = ("COMPLETED" if passed == count else
              "PARTIAL" if passed or any(row.outcome == "PARTIAL" for row in outcomes)
              else "REJECTED")
    try:
        return structural_assertion_result(status, outcomes)
    except (ValidationError, ValueError):
        return "SCOPING_INTERACTION_RECORD_FAILED"


def apply_assertion_parts(
    item: StructuralAssertion, index: int, *, evaluate: Callable[..., dict[str, JsonValue]],
) -> dict[str, JsonValue]:
    """Submit independent components only when the original assertion cannot be accepted."""
    original = evaluate(item, index)
    if original.get("outcome") not in {
        "AMBIGUOUS_SUBJECT", "INSUFFICIENT_BASIS", "INVALID_RELATION",
        "INVALID_ARGUMENTS", "UNSUPPORTED_REPRESENTATION",
    }:
        return original
    if original.get("code") == "STRUCTURAL_SUBJECT_UNRESOLVED" and original.get("field_path") == "subject":
        return original
    recovered = evaluate(item, index, component="ROUTE_PARTS") if (
        item.relation in {"default_route_next_hop", "default_route_via", "route_next_hop", "next_hop_is"}
        and (item.attributes or {}).keys() >= {"prefix", "next_hop"}
    ) else None
    if recovered and recovered.get("outcome") == "PARTIAL":
        # The report and address are preserved as observations. The
        # rejected cross-device ownership claim is not mutated.
        detail = ("Reuse the accepted observations; a RIB report and an interface address "
                  "do not establish a remote next-hop binding. Cite corroborating adjacency "
                  "in the same routing context, or leave ownership unresolved.")
        if any(part.get("fact") == "REMOTE_ADDRESS" and part.get("outcome") == "REJECTED"
               for part in recovered["parts"]):
            detail += " Cite the delivered remote interface address window for that separate fact."
        return {**original, **recovered, "detail": detail}
    parts, refs, changes = [], [], []
    for fact, projected in independent_assertion_parts(item):
        part = evaluate(projected, index, component=fact, interface_owner=(
            item.subject.strip().upper() if item.kind == "relation" else None
        ))
        outcome = part["outcome"]
        if outcome not in ("WRITTEN", "ALREADY_EXISTS"):
            parts.append({"fact": fact, "outcome": "REJECTED", "code": part["code"]})
            continue
        parts.append({"fact": fact, "outcome": outcome, **(
            {"basis_indices": part["basis_indices"]} if "basis_indices" in part else {}
        )})
        refs.extend(part.get("refs") or ())
        changes.extend(part.get("changes") or ())
    if not any(part["outcome"] != "REJECTED" for part in parts):
        return original
    return {**original, "outcome": "PARTIAL", "parts": parts,
            **({"refs": list(dict.fromkeys(refs))[:3]} if refs else {}),
            **({"changes": list(dict.fromkeys(changes))} if changes else {})}
