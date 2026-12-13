"""Reconcile committed messages with issued leases and returned reads."""

from pydantic import JsonValue

from anthill.host.budget import BudgetLedger


def recover_verification_tasks(
    events: tuple[dict[str, JsonValue], ...],
    budget: BudgetLedger | None,
    projection: dict | None,
) -> list[dict[str, JsonValue]]:
    """Derive interrupted work and recover reports from the existing diagnosis journal."""
    tasks: dict[str, dict] = {}
    assignments: dict[str, str] = {}
    leases: dict[str, str] = {}
    reads: dict[str, tuple[str, dict]] = {}
    delivered: set[str] = set()
    for event in events:
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = event["kind"]
        ref = payload.get("assignment_ref")
        request_ref = payload.get("request_ref") or assignments.get(ref)
        if kind == "diagnosis_turn":
            for previous in delivered:
                tasks[previous]["parent_resumed"] = True
            delivered.clear()
        elif kind == "verification_assignment":
            if not isinstance(request_ref, str) or not isinstance(ref, str):
                continue
            assignments[ref] = request_ref
            leases[request_ref] = payload["budget"]["lease_ref"]
            tasks.setdefault(request_ref, {"request_ref": request_ref}).update(
                assignment_ref=ref, state="ISSUED",
            )
        elif kind in {"verification_read_dispatching", "verification_read_returned"}:
            if isinstance(request_ref, str) and isinstance(request_id := payload.get("request_id"), str):
                reads[request_id] = (request_ref, {
                    **payload,
                    "state": "RETURNED_UNCOMMITTED" if kind == "verification_read_returned"
                    else "DISPATCH_UNCONFIRMED",
                })
        elif kind in {"verification_read", "scoping_read"}:
            request = payload.get("request")
            if isinstance(request, dict):
                reads.pop(request.get("request_id"), None)
        elif isinstance(request_ref, str):
            task = tasks.setdefault(request_ref, {"request_ref": request_ref})
            if kind == "verification_started":
                task["state"] = "INTERRUPTED"
                task["started"] = True
            elif kind == "verification_status":
                task.update(state="BLOCKED", interruption=payload["stop_reason"])
            elif kind == "verification_interrupted":
                task.update(state="INTERRUPTED", interruption=payload.get("reason_code"))
            elif kind == "verification_report" and payload.get("agent_reported") and payload.get("report_ref"):
                task.update(state="REPORTED", assignment_ref=ref, report=payload)
            elif kind == "verification_report_delivered":
                task.setdefault("delivery_invocations", []).append(payload.get("invocation"))
                delivered.add(request_ref)
            elif kind == "verification_status_delivered":
                task.setdefault("status_delivery_invocations", []).append(payload.get("invocation"))
                delivered.add(request_ref)

    current_reports = {
        row["request_ref"] for row in (projection or {}).get("verification_reports", ())
        if row["applicable"] and row["delivered"]
    }
    for request_ref, operation in reads.values():
        tasks[request_ref].setdefault("uncommitted_reads", []).append(operation)
    for request_ref, task in tasks.items():
        if task.get("report") is not None:
            task["report_applicability"] = (
                "CURRENT" if request_ref in current_reports
                else "HISTORICAL_OR_UNCHECKED"
            )
        if budget is None or (lease := leases.get(request_ref)) is None:
            continue
        if lease in budget.completed:
            if task["state"] == "ISSUED":
                task["state"] = "INTERRUPTED"
            task["budget_settlement"] = "SETTLED"
            task["resource_usage"] = {
                resource.value: amount for resource, amount in budget.completed[lease].items()
            }
        elif lease in budget.reservations:
            task["budget_settlement"] = "RECONCILIATION_REQUIRED"
        elif lease in budget.released:
            task["budget_settlement"] = "RELEASED"
    return list(tasks.values())
