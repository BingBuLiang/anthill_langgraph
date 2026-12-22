"""Attach optional paper advice after native context selection; never grant evidence."""

import asyncio
import logging
from dataclasses import dataclass

from anthill.host.history import GENERAL, VERIFIER, formal_request

from . import PaperKnowledge, build_from_env
from .native import reviewed_methods, scoping_prefetch_query, snapshot_from_host

FIELD = "paper_method_advice"
log = logging.getLogger(__name__)


def configured():
    try:
        return build_from_env(reviewed=reviewed_methods())
    except Exception as exc:
        log.warning("Paper knowledge disabled: %s", type(exc).__name__)
        return None


@dataclass
class Delivery:
    service: PaperKnowledge
    snapshot: object
    advice: object
    case_id: str
    prepared: object

    def validate(self, tx, wire_context):
        # The provider validates the original native projection independently.
        # Advice is checked against the trusted private task, not its own labels.
        if wire_context.get(FIELD) != self.advice.wire():
            return False
        try:
            current = snapshot_from_host(
                tx,
                self.case_id,
                self.prepared.actor,
                self.prepared.context,
                self.prepared.menu,
                self.prepared.authorize,
            )
            return current is not None and self.service.current(current, self.advice)
        except Exception:
            return False

    def confirmed(self):
        try:
            acknowledged = self.service.delivered(self.snapshot, self.advice)
            if acknowledged:
                log.info(
                    "paper_advice_delivered role=%s method=%s",
                    self.snapshot.role,
                    self.advice.method_id,
                )
            return acknowledged
        except Exception as exc:
            log.warning("Paper delivery acknowledgement skipped: %s", type(exc).__name__)
            return False


def _active_scopes(tx, case_id):
    active = set()
    for actor, row in tx.instances(case_id).items():
        if row["status"] == "DONE":
            continue
        if row["capability"] == GENERAL:
            active.add((case_id, "gda", actor, "", ""))
        elif row["capability"] == VERIFIER:
            assignment = tx.active_request(case_id, actor)
            subject = formal_request(tx, case_id, assignment) if assignment else None
            if subject:
                active.add((case_id, "hva", actor, assignment, subject))
    return active


def attach(store, case_id, prepared, service, measure):
    """Search outside the native transaction; candidate must fit intact input."""
    if service is None:
        return
    try:
        if hasattr(service, "prune"):
            with store.transaction(write=False) as tx:
                active = _active_scopes(tx, case_id)
            service.prune(active, case_id=case_id)
        if prepared.context.get("capability") == "diagnosis.scoping":
            with store.transaction(write=False) as tx:
                query = scoping_prefetch_query(
                    tx,
                    case_id,
                    prepared.actor,
                    prepared.context,
                    prepared.menu,
                    prepared.authorize,
                )
            if query:
                if service.schedule_prefetch(query):
                    log.info("paper_prefetch_scheduled role=scoping")
            return
        if not measure or prepared.handoff:
            return
        with store.transaction(write=False) as tx:
            snapshot = snapshot_from_host(
                tx,
                case_id,
                prepared.actor,
                prepared.context,
                prepared.menu,
                prepared.authorize,
            )
        if snapshot is None:
            return
        advice = service.advise(snapshot)
        if advice is None:
            return
        with store.transaction(write=False) as tx:
            current = snapshot_from_host(
                tx,
                case_id,
                prepared.actor,
                prepared.context,
                prepared.menu,
                prepared.authorize,
            )
        if current is None or not service.current(current, advice):
            return
        candidate = {**prepared.context, FIELD: advice.wire()}
        if prepared.cost(candidate).blocked:
            log.info("paper_advice_dropped reason=capacity role=%s", snapshot.role)
            return
        prepared.context = candidate
        prepared.paper_delivery = Delivery(service, snapshot, advice, case_id, prepared)
        log.info("paper_advice_bound role=%s method=%s", snapshot.role, advice.method_id)
    except Exception as exc:
        # Knowledge is optional. Do not alter the original context on any failure.
        log.warning("Paper advice skipped: %s", type(exc).__name__)


def strip(prepared):
    """Capacity/provider/authority retries always use native context; no stale advice."""
    if FIELD in prepared.context:
        prepared.context = {k: v for k, v in prepared.context.items() if k != FIELD}
    prepared.paper_delivery = None


async def close(service, case_id):
    if service is None:
        return False
    try:
        service.expire_case(case_id)
        await service.close()
    except asyncio.CancelledError:
        return True
    except Exception as exc:
        log.warning("Paper cache cleanup skipped: %s", type(exc).__name__)
    return False
