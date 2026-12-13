"""Host admission and bounded dispatch for the existing Scoping Agent."""

from asyncio import get_running_loop, timeout
from collections.abc import Awaitable, Callable, Collection, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
from json import dumps, loads
from math import isfinite
from re import fullmatch
from sqlite3 import Error as SQLiteError

from pydantic import JsonValue, ValidationError

from anthill.case.evidence_access import EvidenceAccess
from anthill.case.references import ReferenceIssue
from anthill.contracts.communication import ScopingRequestPayload
from anthill.contracts.case import TaskContract
from anthill.contracts.context_pack import ContextPack, EpochMatch
from anthill.contracts.diagnosis import CliReadProposal, DiagnosisReadProposal, SkillLoadProposal
from anthill.case.budget import wire_balance
from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import BudgetExceeded, ContractViolation, PermissionDenied
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.observations import OutputStream
from anthill.contracts.scoping import (
    ScopingGoal,
    ScopingInspectEvidence,
    ScopingResult,
    InitialScopingHandoff,
    DirectedScopingReturn,
    ScopingReturnResult,
    ScopingReturnTrigger,
    ScopingRemoval,
)
from anthill.contracts.topology_update import (
    MAX_STRUCTURAL_ASSERTIONS,
    MAX_STRUCTURAL_ITEM_BYTES,
    ScopingStructuralAssertions,
    StructuralAssertion,
    StructuralAssertionArguments,
    StructuralAssertionOutcome,
    structural_assertion_result,
    validate_structural_assertion,
)
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.native_tools import (
    argument_failure,
    error_result,
    exposed_tools,
    rejected_exchange,
    suppress_delivered_fact_duplicates,
    tool_arguments,
    tool_calls,
    tool_failure,
    tool_result,
)
from anthill.diagnosis.agents.structured import ModelDelivery, NativeHistoryBatch, invoke_with_delivery
from anthill.diagnosis.scoping.agent import ModelScopingAgent
from anthill.diagnosis.scoping.native_tools import (
    ScopingToolAvailability,
    scoping_native_action,
    scoping_native_tools,
)
from anthill.infrastructure.agent_backends.model_debug import (
    LocalGroupedInteractionArchive,
    scoping_assertion_private_bound,
)
from anthill.knowledge.skills import SkillSessionState
from anthill.network.cli_topology import source_locator
from anthill.network.raw_outputs import MAX_WINDOW_BYTES, RawOutputError
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT

SCOPING_ROLE = "diagnosis.scoping"
MAX_NO_PROGRESS = 3
MAX_REJECTED_DISCOVERIES = 2
MAX_DISCOVERY_CORRECTIONS = 4
_SCOPING_BATCH_UPDATES = 1
_SCOPING_BATCH_HANDOFFS = 1
_SCOPING_BATCH_INDEPENDENT_ACTIONS = 4
_SCOPING_MAX_RETRIES = 1
RESULT_RELATION_LIMIT = 16
_EVIDENCE_BUDGET_ERRORS = {
    f"{resource.value}_EXHAUSTED": resource
    for resource in (
        BudgetResource.MODEL_RAW_BYTES, BudgetResource.EVIDENCE_ACCESS, BudgetResource.ARCHIVE_SCAN_BYTES,
    )
}
_ARCHIVE_INTEGRITY_CODES = {
    "RAW_OUTPUT_DIGEST_MISMATCH", "RAW_OUTPUT_SIZE_MISMATCH", "OBSERVATION_ARCHIVE_SIZE_MISMATCH",
}
_ASSERTION_SCHEMA = StructuralAssertionArguments.model_json_schema()
_ASSERTION_ITEM_SCHEMA = {
    **_ASSERTION_SCHEMA["properties"]["assertions"]["items"], "$defs": _ASSERTION_SCHEMA["$defs"],
}
_PARSER_UPDATE_EXAMPLES = 4


def _scoping_issue(
    code: str, *, reason: str | None = None, **extra: JsonValue,
) -> dict[str, JsonValue]:
    """Host-owned Scoping admission feedback. Callers read `code`, not a prefix string."""
    payload: dict[str, JsonValue] = {
        "stage": "HOST_ADMISSION",
        "code": code,
        "reason": reason or code,
    }
    payload.update(extra)
    return payload


def _assertion_rejection(index: int, code: str) -> StructuralAssertionOutcome:
    # Raw exception details can contain private input, a hidden identity or a
    # filesystem path. Map only a small host-owned vocabulary to the native result.
    if "ENDPOINT" in code or code.startswith("INVALID_RELATION"):
        outcome, detail = "INVALID_RELATION", "The supplied material does not establish this relation and its endpoints."
    elif any(part in code for part in ("AUTHORIZ", "PERMISSION", "SCOPE_MISMATCH", "SOURCE_UNAVAILABLE")):
        outcome, detail = "SOURCE_NOT_AUTHORIZED", "Use current, delivered material permitted for this subject."
    elif any(part in code for part in ("AMBIGU", "IDENTITY", "UNKNOWN_DEVICE", "REF_UNAVAILABLE", "SUBJECT")):
        outcome, detail = "AMBIGUOUS_SUBJECT", "The subject or its scope cannot be uniquely located from the supplied material."
    elif any(part in code for part in ("UNSUPPORTED", "RESERVED")):
        outcome, detail = "UNSUPPORTED_REPRESENTATION", "This representation cannot be used for the supplied assertion."
    else:
        outcome, detail = "INSUFFICIENT_BASIS", "The cited range does not establish the submitted assertion."
    return StructuralAssertionOutcome(index=index, outcome=outcome, code=outcome, detail=detail)


def _invalid_assertion(index: int, error: ValueError) -> StructuralAssertionOutcome:
    """Use the existing redacted validation vocabulary, never Pydantic input/exception text."""
    path = f"assertions[{index}]"
    detail = f"Use valid UTF-8 JSON and keep each assertion within {MAX_STRUCTURAL_ITEM_BYTES} bytes."
    if isinstance(error, ValidationError):
        locations = error.errors(include_input=False, include_url=False, include_context=False)
        if any(
            len(issue["loc"]) == 3 and issue["loc"][-1:] == ("[key]",)
            and "attributes" in issue["loc"][:2]
            for issue in locations
        ):
            path += ".attributes.<key>"
            detail = (
                "Attribute key: use 1–64 characters, starting with an ASCII letter, followed by "
                "letters, digits, spaces or underscores. Put addresses "
                "or prefixes in an attribute value, not in a key."
            )
        elif any(issue["loc"] for issue in locations):
            issues = argument_failure(error, _ASSERTION_ITEM_SCHEMA).detail
            if issues:
                field = str(issues[0]["field_path"])
                if field != "$":
                    path += f".{field}"
                detail = issues[0]["message"]
        elif any(issue["type"] == "value_error" for issue in locations):
            detail = "Pair each relation with its target. List each attribute and source once."
    return StructuralAssertionOutcome(
        index=index, outcome="INVALID_ARGUMENTS", code="INVALID_TOOL_ARGUMENTS",
        field_path=path[:128], detail=detail.encode()[:512].decode(errors="ignore"),
    )


def _present_parser_updates(updates: dict, basis: dict, observation_id: str) -> dict:
    """Small discovery hints for real current updates, not a second topology view."""
    result = {}

    def derived_here(source: dict) -> bool:
        if source.get("origin") != "OBSERVATION_DERIVED":
            return False
        if observation_id in source.get("observation_refs", ()):
            # Edge query support resolves evidence IDs to authorized Observation roots.
            return True
        return any(
            ref in (observation_id, f"observation:{observation_id}")
            or ((locator := source_locator(ref)) is not None and locator[0] == observation_id)
            for ref in source.get("refs", source.get("material_refs", ()))
        )

    for group, mode, ref_field in (
        ("nodes", "GET_NODE", "node_ref"), ("edges", "GET_RELATION_DETAIL", "relation_ref"),
    ):
        if not (raw := updates.get(group)):
            continue
        samples = []
        for ref in raw["refs"]:
            if (row := basis.get(ref)) is None:
                continue
            kind = row.get("object", {}).get("object_type") if group == "nodes" else row.get("relation_type")
            if not isinstance(kind, str) or kind == "OPEN":
                continue
            fields = {
                field for field, sources in row.get("attribute_sources", {}).items()
                if fullmatch(r"[a-z][a-z0-9_]{0,47}", field) and any(derived_here(s) for s in sources)
            }
            if not fields and not any(derived_here(source) for source in row.get("sources", ())):
                continue
            samples.append({"id": ref, "category": kind, "fields": sorted(fields)[:_PARSER_UPDATE_EXAMPLES]})
        if samples:
            # Favor useful typed facts over generic anchors when the producer recorded both.
            samples.sort(key=lambda item: (item["category"] == "DEVICE", not item["fields"]))
            result[group] = {
                **({"count": raw["count"]} if len(samples) == len(raw["refs"]) else {}),
                "examples": samples[:_PARSER_UPDATE_EXAMPLES],
                "query": {"tool": "explore", "mode": mode, "ref_field": ref_field},
            }
    return result


def _issue_code(feedback: JsonValue | None) -> str | None:
    if isinstance(feedback, dict):
        code = feedback.get("code")
        return str(code) if isinstance(code, str) else None
    if isinstance(feedback, str) and feedback:
        return feedback.partition(":")[0]
    return None


@dataclass(frozen=True, slots=True)
class ScopingLimits:
    max_reads: int | None = None
    max_calls: int | None = 18
    max_accesses: int | None = None
    max_raw_bytes: int | None = 64 * 1024
    seconds: float | None = 180
    case_reserve: tuple[tuple[BudgetResource, int], ...] = (
        (BudgetResource.LLM_CALL, 3),
        (BudgetResource.NETWORK_READ, 2),
        (BudgetResource.EVIDENCE_ACCESS, 16),
        (BudgetResource.ARCHIVE_SCAN_BYTES, 16 * 1024 * 1024),
        (BudgetResource.MODEL_RAW_BYTES, 32 * 1024),
    )
    parent_reserve: tuple[tuple[BudgetResource, int], ...] = (
        (BudgetResource.LLM_CALL, 1),
        (BudgetResource.EVIDENCE_ACCESS, 1),
        (BudgetResource.ARCHIVE_SCAN_BYTES, 2 * 1024 * 1024),
        (BudgetResource.MODEL_RAW_BYTES, 4 * 1024),
    )
    working_set_bytes: int | None = None
    wide_topology: bool = False

    def __post_init__(self) -> None:
        if any(value is not None and (type(value) is not int or value < 0) for value in (
            self.max_reads, self.max_calls, self.max_accesses, self.max_raw_bytes,
        )):
            raise ValueError("Scoping limits must be nonnegative")
        if self.working_set_bytes is not None and (
            type(self.working_set_bytes) is not int or self.working_set_bytes <= 0
        ):
            raise ValueError("Scoping working_set_bytes must be a positive integer")
        if self.seconds is not None and (not isfinite(self.seconds) or self.seconds <= 0):
            raise ValueError("Scoping needs a positive time limit")
        for reserve in (self.case_reserve, self.parent_reserve):
            if len(dict(reserve)) != len(reserve) or any(amount < 0 for _, amount in reserve):
                raise ValueError("Scoping reserves must be unique and nonnegative")


INITIAL_SCOPING_LIMITS = ScopingLimits(max_calls=8, max_raw_bytes=24 * 1024)

RESEARCH_SCOPING_LIMITS = ScopingLimits(
    max_reads=None, max_calls=None, max_accesses=None, max_raw_bytes=None, seconds=None, wide_topology=True,
)

DELEGATED_SCOPING_LIMITS = ScopingLimits(
    max_calls=12, seconds=60,
    case_reserve=((BudgetResource.LLM_CALL, 1),),
)


def scoping_archive_record_limit(attempts: int) -> int:
    """Bound private records from the Initial pass's fixed call allowance.

    Each charged attempt can yield one trusted assistant. An admitted batch
    contributes up to six native outcomes (including one aggregate), plus four
    private assertion outcomes with no synthetic native tool messages.
    Feedback wire is recorded once per later attempt, including retries; there
    is no prior feedback on the first attempt. Reserve its unused slot for a
    final eligible wire captured before a debit that fails. Terminal handoff
    uses a batch slot; the Case termination event resides in ordinary Trace.
    """
    outcomes = _SCOPING_BATCH_UPDATES + _SCOPING_BATCH_HANDOFFS + _SCOPING_BATCH_INDEPENDENT_ACTIONS
    return attempts * (1 + outcomes + MAX_STRUCTURAL_ASSERTIONS + 1)


def scoping_goal_key(goal: ScopingGoal) -> str:
    data = goal.model_dump(mode="json", exclude={
        "mode", "observation_refs", "span_refs", "relation_refs", "evidence_refs",
    })
    data["boundary_devices"] = sorted({item.upper() for item in goal.boundary_devices})
    data["known_objects"] = sorted(
        dumps(obj.model_dump(mode="json"), sort_keys=True) for obj in goal.known_objects
    )
    data["structural_unknowns"] = sorted({item.strip() for item in goal.structural_unknowns})
    data["hypothesis_refs"] = sorted(set(goal.hypothesis_refs))
    return dumps(data, sort_keys=True)


def validate_scoping_goal(
    goal: ScopingGoal,
    task: TaskContract,
    hypothesis_refs: Collection[str],
    observation_refs: Collection[str],
    relation_refs: Collection[str],
    evidence_refs: Collection[str],
    access: EvidenceAccess | None,
) -> None:
    devices = {name.upper() for name in goal.boundary_devices}
    if not all(task.can_read(device) for device in devices):
        raise ContractViolation("SCOPING_BOUNDARY_NOT_AUTHORIZED")
    if not any(obj.identity.get("device", "").upper() in devices for obj in goal.known_objects):
        raise ContractViolation("SCOPING_REQUIRES_KNOWN_ANCHOR")
    if not set(goal.hypothesis_refs) <= set(hypothesis_refs):
        raise ContractViolation("SCOPING_UNKNOWN_HYPOTHESIS")
    if not set(goal.observation_refs) <= set(observation_refs):
        raise ContractViolation("SCOPING_INVALID_OBSERVATION_REF")
    if not set(goal.relation_refs) <= set(relation_refs):
        raise ContractViolation("SCOPING_INVALID_RELATION_REF")
    if not set(goal.evidence_refs) <= set(evidence_refs):
        raise ContractViolation("SCOPING_INVALID_EVIDENCE_REF")
    if any(access is None or not access.has_span(ref) for ref in goal.span_refs):
        raise ContractViolation("SCOPING_INVALID_SPAN_REF")


_FINAL_INTERACTION = (
    "Investigation has ended. Call handoff once using committed, currently visible knowledge. "
    "Report gaps and limitations."
)

_RETURN_REASONS = {
    "TOOL_CALL_REQUIRED": "The previous text response did not submit a handoff.",
    "NO_PROGRESS": "The investigation reached the consecutive no-progress limit.",
    "MODEL_BUDGET": "The last available Scoping model call is reserved for handoff.",
}


def _return_only_input(trigger: ScopingReturnTrigger, *, directed: bool = False) -> dict:
    return {
        "phase": "RETURN_ONLY",
        "termination": {"trigger": trigger, "reason": _RETURN_REASONS[trigger]},
        "allowed_actions": ["report" if directed else "handoff"],
        "remaining_resources_basis": "BEFORE_THIS_REQUEST_CHARGE",
        "final_instruction": (
            _FINAL_INTERACTION.replace("handoff", "report") if directed else _FINAL_INTERACTION
            + " If you cannot cite a supported source, leave that statement out. "
            "A PARTIAL handoff may report unresolved premises and limitations without sources."
        ),
    }


def _handoff_evidence_card(windows: Sequence[dict], question: str | None) -> dict | None:
    """Offer the existing handoff using only sources present in this request."""
    entries: dict[tuple[str, str], dict] = {}
    seen: set[str] = set()
    for row in windows:
        ref = row.get("evidence_ref")
        if (
            not isinstance(ref, str) or not ref or ref in seen
            or row.get("stream") != "stdout" or row.get("text_lossy")
            or row.get("epoch_match") != EpochMatch.MATCH.value
            or not row.get("text") or not row.get("device")
        ):
            continue
        seen.add(ref)
        device = row["device"]
        command = row.get("command") or row.get("operation") or ""
        entry = entries.setdefault((device, command), {"device": device, "source_refs": []})
        if command:
            entry["command"] = command
        entry["source_refs"].append(ref)
        if len(seen) == 6:
            break
    if not entries:
        return None
    return {
        "question": (
            question if question and len(question.encode("utf-8")) <= 768
            else "Use the original user task and its scope above."
        ),
        "delivered": list(entries.values()),
        "available_actions": (
            "If these references already answer the assigned question, use handoff now "
            "and distinguish configured declarations, captured state, and what the evidence "
            "cannot establish. No topology update has to succeed first. If the question remains "
            "materially unanswered and evidence is obtainable, use observe or look for that missing material."
        ),
    }


def _device_connections(graph: dict) -> list[dict]:
    """Index a few visible connections by device, not a second set of graph facts."""
    relevant = {"ROUTE_NEXT_HOP", "PHYSICAL_LINK", "NEIGHBOR_REPORTED",
                "REFERENCE_BINDING", "REPORTED_CONNECTIVITY"}
    edges = {edge["id"]: edge for edge in graph.get("edges", ()) if edge["relation_type"] in relevant}
    devices: dict[str, dict] = {}

    def add(endpoint: dict, field: str, ref: str) -> None:
        device = endpoint.get("identity", {}).get("device")
        if not device or (device not in devices and len(devices) >= 4):
            return
        entry = devices.setdefault(device, {"device": device})
        refs = entry.setdefault(field, [])
        if len(refs) < 4 and ref not in refs:
            refs.append(ref)

    # Reserve slots for task-ranked unresolved pairs before indexing background.
    # A candidate target is not an endpoint of the recorded route relation.
    for row in graph.get("reference_associations", ()):
        if edge := edges.get(row["report_ref"]):
            add(edge["source_object"], "relation_refs", edge["id"])
            for match in row["matches"]:
                add(match["endpoint"], "candidate_for", edge["id"])
    for edge in edges.values():
        for endpoint in (edge["source_object"], edge["target_object"]):
            add(endpoint, "relation_refs", edge["id"])
    for node in graph.get("nodes", ()):
        obj = node["object"]
        if obj["object_type"] == "INTERFACE" and obj["identity"].get("device") in devices:
            add(obj, "interface_refs", node["id"])
    return list(devices.values())


def _removal_rejected(feedback: dict) -> None:
    feedback.update(status="REJECTED", knowledge_committed=False,
                    next_actions="Use current delivered material for a visible item, or report the remaining gap.")


async def investigate_structure(
    *,
    agent: ModelScopingAgent,
    delegation_id: str,
    goal: ScopingGoal,
    pack: Callable[[], ContextPack],
    project: Callable[[ContextPack], dict],
    read: Callable[[DiagnosisReadProposal | CliReadProposal, bool], Awaitable[
        tuple[bool, JsonValue | None] | tuple[bool, JsonValue | None, str]
        | tuple[bool, None, str, dict[str, JsonValue], bool]
    ]],
    load_skill: Callable[[SkillLoadProposal], tuple[bool, str | None]],
    access: EvidenceAccess | None,
    remove: Callable[[ScopingRemoval, Collection[str]], dict[str, JsonValue]] | None = None,
    prepare_assertions: Callable[
        [Collection[str], str, str], Callable[[StructuralAssertion, int], dict[str, JsonValue]]
    ] | None = None,
    evidence_delivered: Callable[[Collection[str]], None] = lambda _: None,
    available: Callable[[BudgetResource], int | float | None],
    seconds: Callable[[], float],
    case_seconds: Callable[[], float | None] = lambda: None,
    audit: Callable[[str, dict[str, JsonValue]], None],
    check_retry: Callable[[], None] = lambda: None,
    charge_model_call: Callable[[], None] | None = None,
    current_read_operations: Callable[[], dict[str, list[str]]] | None = None,
    material_refs: Callable[[], Collection[str]] | None = None,
    topology_delivered: Callable[[Collection[str]], None] = lambda _: None,
    named_topology: Callable[[str], None] = lambda _: None,
    research_topology: bool = False,
    directed_payload: ScopingRequestPayload | None = None,
    validate_directed_wire: Callable[[dict], None] | None = None,
    confirm_directed_wire: Callable[[dict, str], None] | None = None,
    validate_handoff: Callable[[InitialScopingHandoff | DirectedScopingReturn, str, str, tuple[Callable[[], None], ...]], None] | None = None,
    prepare_initial_handoff: Callable[
        [dict, Callable[[dict], dict] | None], tuple[dict | None, dict]
    ] | None = None,
    knowledge_delivered: Callable[[Collection[str]], None] = lambda _: None,
    semantic_state: Callable[[], object] = lambda: None,
    material_identity: Callable[[str], object] = lambda ref: ref,
    original_task: str | None = None,
    bind_history_authority: Callable[[list[dict]], Callable[[], None]] | None = None,
    delegated_archive: LocalGroupedInteractionArchive | None = None,
    removal_feedback: Callable[[tuple[dict, ...]], tuple[dict, Callable[[], None]] | None] | None = None,
    bind_delegated_history: Callable[
        [dict, tuple[dict, ...], Callable[[str, OutputStream, str, RawOutputError], None]], Callable[[], None]
    ] | None = None,
) -> tuple[ScopingReturnResult | InitialScopingHandoff | DirectedScopingReturn | None, str, int, ScopingReturnTrigger | None]:
    """Execute one serial assignment against the remaining global budget."""
    no_progress = calls = 0
    initial = goal.mode == "INITIAL_SCOPE"
    terminal_tool = "report" if directed_payload is not None else "handoff"
    rejected_updates: dict[str, int] = {}
    attempts = wire_balance(available(BudgetResource.LLM_CALL))
    max_archive_records = scoping_archive_record_limit(attempts) if initial and attempts is not None else None
    messages: list[dict] = []
    # 'messages' is the current exchange's disposable projection. Confirmed
    # historical tool content comes from the actual wire, not its pending plan.
    history: list[dict] = []
    history_authority: list[Callable[[], None]] = []
    actor = f"{SCOPING_ROLE}:{delegation_id}"
    delegated_history: list[NativeHistoryBatch] = []
    dependencies: dict[str, dict[tuple[str, str], Callable[[], None]]] = {}
    broken_archives: set[tuple[str, OutputStream, str]] = set()

    def note_archive_failure(obs: str, stream: OutputStream, digest: str, error: RawOutputError) -> None:
        if str(error) in _ARCHIVE_INTEGRITY_CODES:
            broken_archives.add((obs, stream, digest))

    def verify_sources(sources: dict[tuple[str, str], Callable[[], None]]) -> None:
        for verify in sources.values():
            verify()

    producing_invocation = None
    task_message = None
    retrieved: set[str] = set()
    confirmed_material: set[tuple] = set()
    confirmed_knowledge: set[str] = set()
    confirmed_coverage: dict[tuple, list[list[int]]] = {}
    coverage_changes = 0
    topology_confirmations = 0
    confirmed_catalog_entries: set[tuple[str, str]] = set()
    pending_tool_deliveries = []
    pending_hints = []
    correction = None
    committed_knowledge = False
    record_failure = False

    handoff_deadline: float | None = None
    loop = get_running_loop()

    def start_handoff() -> None:
        nonlocal handoff_deadline
        if initial and handoff_deadline is None:
            handoff_deadline = loop.time() + agent.handoff_timeout_seconds

    def time_left() -> float:
        if handoff_deadline is None:
            return seconds()
        left = handoff_deadline - loop.time()
        case_left = case_seconds()
        return left if case_left is None else min(left, case_left)

    def remaining_resources() -> dict:
        return {
            resource.value: wire_balance(available(resource))
            for resource in (BudgetResource.LLM_CALL, BudgetResource.NETWORK_READ,
                             BudgetResource.EVIDENCE_ACCESS, BudgetResource.ARCHIVE_SCAN_BYTES,
                             BudgetResource.MODEL_RAW_BYTES)
        } | {"seconds": max(0, time_left())}

    def record(kind: str, message: dict, invocation: str, **origin: JsonValue) -> dict:
        binding = {
            "delegation_id": delegation_id, "invocation": invocation,
            "round": calls, **origin,
        }
        if not initial and delegated_archive is None:
            return {}  # Direct, non-persistent harnesses have no private store.
        try:
            if initial:
                meta = agent.store_scoping_interaction(
                    kind, binding, message, max_records=max_archive_records,
                )
            else:
                assert delegated_archive is not None
                binding["actor"] = actor
                meta = delegated_archive.append(kind, binding, message)
        except OSError:
            # Never put an OS path or private record contents on ordinary Trace.
            meta = {"status": "UNAVAILABLE"}
        audit("scoping_interaction_" + kind, {
            **binding, "role": message.get("role"),
            **({"tool_call_id": message["tool_call_id"]} if "tool_call_id" in message else {}),
            "record": meta,
        })
        return meta

    def record_result(message: dict, invocation: str, detached: dict | None = None) -> None:
        nonlocal record_failure
        item = message
        if detached is not None:
            sources = [{key: item for key, item in window.items() if key != "text"}
                       for window in detached.get("windows", ())]
            item = {**message, "detached_feedback": {
                **{key: value for key, value in detached.items() if key != "windows"},
                **({"window_source_refs": sources} if sources else {}),
            }}
        record_failure |= record("tool_outcome", item, invocation).get("status") != "SAVED"

    def add_result(message: dict, invocation: str, detached: dict | None = None, *,
                   recorded: bool = False) -> None:
        if (initial or delegated_archive is not None) and not recorded:
            record_result(message, invocation, detached)
        messages.append(message)

    def skip_budget(invocation: str, tool_id: str, resource: BudgetResource) -> dict[str, JsonValue]:
        code = "SKIPPED_BUDGET_EXHAUSTED"
        skipped = {"status": "SKIPPED", "code": code, "resource": resource.value}
        add_result(tool_result(tool_id, skipped), invocation)
        audit("scoping_tool_result", {"invocation": invocation, "tool_call_id": tool_id, **skipped})
        return _scoping_issue(code, resource=resource.value)

    while True:
        if delegated_archive is not None and not all(delegated_archive.room()):
            return None, "SCOPING_INTERACTION_RECORD_FAILED", calls, None
        if time_left() <= 0:
            return None, "SCOPING_DEADLINE", calls, None
        remaining = available(BudgetResource.LLM_CALL)
        if remaining <= 0:
            return None, "SCOPING_MODEL_BUDGET", calls, None
        # Initial Scoping may honestly return only gaps, even with no delivered evidence.
        # The normal budget, deadline and wire authority checks still apply to that one return.
        if not initial and no_progress >= MAX_NO_PROGRESS and not (
            pending_tool_deliveries or confirmed_material or confirmed_coverage or committed_knowledge
        ):
            return None, "SCOPING_NO_PROGRESS", calls, None
        trigger: ScopingReturnTrigger | None = None
        if correction and correction.get("code") == "TOOL_CALL_REQUIRED":
            trigger = "TOOL_CALL_REQUIRED"
        elif no_progress >= MAX_NO_PROGRESS:
            trigger = "NO_PROGRESS"
        elif remaining == 1:
            trigger = "MODEL_BUDGET"
        terminal = trigger is not None
        if terminal:
            start_handoff()
        discovery_paused = (
            len(rejected_updates) >= MAX_DISCOVERY_CORRECTIONS
            or any(n >= MAX_REJECTED_DISCOVERIES for n in rejected_updates.values())
        )
        try:
            check_retry()
        except (ContractViolation, PermissionDenied, BudgetExceeded) as exc:
            return None, str(exc), calls, None

        context = pack()
        reference_snapshot = frozenset(material_refs()) if material_refs is not None else None
        cursor_snapshot = access.cursor_refs() if access is not None else frozenset()
        accesses_left = available(BudgetResource.EVIDENCE_ACCESS) if access else 0
        material_count = len(confirmed_material)
        coverage_before = coverage_changes
        topology_before = topology_confirmations
        catalog_before = len(confirmed_catalog_entries)
        knowledge_count = len(confirmed_knowledge)
        state_before = semantic_state()
        new_observation = False
        restored_folded = False
        calls += 1
        audit("scoping_input", {
            "round": calls,
            "invocation_id": f"{delegation_id}:{calls}",
            **({"private_interaction_record_limit": max_archive_records} if initial and calls == 1 else {}),
            "scope_revision": context.investigation_scope.revision,
            "observation_refs": [row.observation_id for row in context.observation_summary],
            "evidence_refs": [row.evidence_id for row in context.evidence_summary],
            "span_refs": [row.span_id for row in context.retained_spans],
            "topology_refs": [row.id for row in (*context.topology.nodes, *context.topology.edges)],
        })
        calls_in_response = []
        batch_issue = None
        received: dict | None = None
        try:
            async with timeout(max(0, time_left())) as turn_timeout:
                payload = {
                    "mode": goal.mode,
                    "scoping_goal": goal.model_dump(
                        mode="json", exclude_defaults=True,
                        exclude={"hypothesis_refs", "mode", "boundary_devices"},
                    ),
                    "context_pack": project(context),
                    "remaining_resources": remaining_resources(),
                }
                if directed_payload is not None:
                    payload["scoping_request"] = directed_payload.model_dump(mode="json", exclude={"kind"})
                    payload.pop("scoping_goal")
                if trigger is not None:
                    payload.update(_return_only_input(trigger, directed=directed_payload is not None))
                knowledge_refs = {
                    (item.skill_id, item.section_id, item.content_digest):
                    SkillSessionState.canonical_ref(item)
                    for item in context.knowledge_slices
                }
                projected_context = payload["context_pack"]
                if projected_context.get("knowledge_slices"):
                    for item in projected_context["knowledge_slices"]:
                        item.pop("referenced_by_hypotheses", None)
                if correction is not None:
                    payload["protocol_feedback"] = correction
                correction = None
                operations = context.authorized_investigation.get("network_read_operations_by_device", {})
                device_operations = {
                    name: frozenset(op for op in ops if op != "READ_CLI")
                    for name, ops in operations.items() if ops
                }
                availability = ScopingToolAvailability(
                    device_operations=device_operations,
                    network_reads_available=True,
                    topology_update_available=prepare_assertions is not None and not discovery_paused,
                    cli_available=any("READ_CLI" in ops for ops in operations.values()),
                    cli_devices=frozenset(name for name, ops in operations.items() if "READ_CLI" in ops),
                    evidence_available=accesses_left != 0,
                    relations_available=(
                        accesses_left != 0 and getattr(access, "relations", None) is not None
                    ),
                    skills_available=True,
                )
                terminal_availability = replace(
                    availability, network_reads_available=False, topology_update_available=False,
                    evidence_available=False, skills_available=False, relations_available=False,
                )
                current_ids = tuple(item["tool_call_id"] for item in messages if item["role"] == "tool")
                current_assistant_index = None
                sent_batch: list[dict] = []
                sent_authority: Callable[[], None] | None = None
                previous = tuple(messages) if not initial else ()
                previous_invocation = producing_invocation
                previous_sources = dict(dependencies.get(previous_invocation, ()))
                response_sources: dict[tuple[str, str], Callable[[], None]] = {}
                sent_exchange: tuple[dict, ...] = ()
                integrity_failure: str | None = None
                removal_ack: tuple[dict, Callable[[], None]] | None = None

                def authorize_current() -> None:
                    nonlocal integrity_failure
                    try:
                        verify_sources(previous_sources)
                    except RawOutputError as exc:
                        if (code := str(exc)) in _ARCHIVE_INTEGRITY_CODES:
                            integrity_failure = code
                        raise

                if previous and previous_invocation and bind_delegated_history is not None:
                    previous_sources["outcome", previous_invocation] = bind_delegated_history(
                        {"history_assistant": previous[0]},
                        tuple(loads(row["content"]) for row in previous[1:]), note_archive_failure,
                    )
                if initial:
                    if task_message is None:
                        task_message = {
                            "role": "user", "content": dumps(agent.project_payload({
                                **{key: payload[key] for key in ("mode", "scoping_goal")},
                                **({"original_user_task": original_task} if original_task is not None else {}),
                            }), ensure_ascii=False),
                        }
                    del payload["mode"], payload["scoping_goal"]
                    wire = [task_message, *history, *messages]
                    if messages:
                        current_assistant_index = 1 + len(history)
                else:
                    wire = list(previous)
                wire.append({"role": "user", "content": dumps(agent.project_payload(payload), ensure_ascii=False)})
                invocation = f"{delegation_id}:{calls}"

                def receive_response(response: dict) -> None:
                    nonlocal received
                    if initial:
                        received = deepcopy(response)
                    else:
                        received = deepcopy({key: value for key, value in response.items()
                                             if key in {"role", "content", "tool_calls", "refusal", "name"}})
                        dependencies[invocation] = dict(response_sources)
                    meta = record("assistant_received", received, invocation)
                    if (initial or delegated_archive is not None) and meta.get("status") not in {
                        "SAVED", "SAVED_WITH_OMISSION",
                    }:
                        raise ModelCallFailed(
                            "SCOPING_INTERACTION_RECORD_FAILED",
                            code="SCOPING_INTERACTION_RECORD_FAILED", stage="HOST_RECORD",
                        )
                    # Optional unsafe public prose is not made visible by the
                    # fact that the complete action was retained.
                    for field in meta.get("omitted_fields", ()):
                        if field in {"content", "refusal"}:
                            received.pop(field, None)

                def validate_history(actual: Sequence[dict]) -> None:
                    for require_valid in history_authority:
                        require_valid()
                    if bind_history_authority is not None:
                        # Audit and check the new disclosure ahead of physical dispatch.
                        actual = delivery.proof_messages(actual)
                        current_results = current_wire_results(actual)
                        current_view = next(row for row in reversed(actual) if row["role"] == "user")
                        bind_history_authority([*current_results, current_view])

                def current_wire_results(actual: Sequence[dict]) -> list[dict]:
                    if not initial:
                        return list(delivery.current_wire_results(actual))
                    if current_assistant_index is None:
                        return []
                    offset = int(actual[0].get("role") == "system")
                    start = current_assistant_index + offset + 1
                    return list(actual[start:start + len(current_ids or ())])

                def on_sent(actual: Sequence[dict]) -> None:
                    nonlocal sent_batch, sent_authority, sent_exchange
                    sent_batch = deepcopy(current_wire_results(actual))
                    if not initial:
                        current, results = delivery.current_material(actual)
                        response_sources.clear()
                        for old in delivery.sent_history(actual):
                            response_sources.update(dependencies[old.invocation])
                        sent_exchange = ()
                        if sent_batch and previous_invocation:
                            sent_exchange = (deepcopy(actual[-len(sent_batch) - 2]), *sent_batch)
                            meta = record("tools_sent", {"messages": sent_batch}, previous_invocation,
                                          sent_invocation=invocation)
                            if delegated_archive is not None and meta.get("status") != "SAVED":
                                raise ModelCallFailed(
                                    "SCOPING_INTERACTION_RECORD_FAILED",
                                    code="SCOPING_INTERACTION_RECORD_FAILED", stage="HOST_RECORD",
                                )
                            response_sources.update(previous_sources)
                        if bind_delegated_history is not None:
                            response_sources["input", invocation] = bind_delegated_history(
                                current, results, note_archive_failure,
                            )
                        if removal_ack is not None:
                            expected, authorize_removal = removal_ack
                            if current["context_pack"].get("topology_mutation_feedback") != expected:
                                raise ModelCallFailed(
                                    "SCOPING_REMOVAL_ACK_WIRE_CHANGED", stage="HOST_DISPATCH",
                                )
                            authorize_removal()
                            response_sources["removal_ack", invocation] = authorize_removal
                        return
                    if sent_batch:
                        meta = record("tools_sent", {"messages": sent_batch}, invocation,
                                      producing_invocation=producing_invocation,
                                      disclosure_stage="FINAL_WIRE_BEFORE_TRANSPORT",
                                      tool_call_ids=list(current_ids or ()))
                        if meta.get("status") != "SAVED":
                            raise ModelCallFailed(
                                "SCOPING_INTERACTION_RECORD_FAILED",
                                code="SCOPING_INTERACTION_RECORD_FAILED", stage="HOST_RECORD",
                            )
                    if bind_history_authority is not None:
                        proof = delivery.proof_messages(actual)
                        sent_authority = bind_history_authority([*current_wire_results(proof), proof[-1]])

                def prepare(wire: object, fits: Callable[[object], bool]) -> object:
                    nonlocal removal_ack
                    removal_ack = None
                    assert isinstance(wire, list)
                    try:
                        check_retry()
                    except ContractViolation as exc:
                        raise ModelCallFailed("SCOPING_RETRY_CONTEXT_CHANGED") from exc
                    projected = [dict(message) for message in wire]
                    current_projection = current_wire_results(projected)
                    by_call = {message["tool_call_id"]: message for message in current_projection
                               if message["role"] == "tool"}
                    entries = []

                    for tool_id, state in pending_tool_deliveries:
                        if not initial and tool_id not in by_call:
                            continue  # An unauthorized immediate causal unit was withheld.
                        checked = access.revalidate_detached(
                            state, f"{delivery.invocation}:{tool_id}", current_only=terminal,
                        )[0]
                        if checked.get("windows"):
                            checked = {**checked, "windows": [
                                {**window, "tool_call_id": tool_id} for window in checked["windows"]
                            ]}
                        message = by_call[tool_id]
                        content = loads(message["content"])
                        content["evidence_access_feedback"] = checked
                        entries.append((message, content, checked))
                    for message, observation_id in pending_hints:
                        if not initial and message["tool_call_id"] not in by_call:
                            continue
                        sent = by_call[message["tool_call_id"]]
                        content = loads(sent["content"])
                        hint = access.archived_stdout_hint(observation_id, include_incomplete=True)
                        content["evidence_access_feedback"] = (
                            {**content["evidence_access_feedback"], "archive": hint} if hint else
                            {"status": "REJECTED", "code": "EVIDENCE_NOT_AUTHORIZED"}
                        )
                        sent["content"] = dumps(agent.project_payload(content), ensure_ascii=False)
                    parser_disclosures = []
                    if initial:
                        detached_content = {message["tool_call_id"]: body for message, body, _ in entries}
                        basis = None
                        for tool_id, message in by_call.items():
                            body = detached_content.get(tool_id)
                            if body is None:
                                body = loads(message["content"])
                            if not (updates := body.pop("committed_parser_updates", None)):
                                continue
                            if basis is None:
                                select = getattr(access, "relations", None)
                                basis = select().citation_basis() if select is not None else {}
                            summary = _present_parser_updates(updates, basis, body["observation_id"])
                            if summary:
                                body["committed_parser_updates"] = summary
                            parser_disclosures.append((message, body))
                    current = loads(projected[-1]["content"])
                    view = current["context_pack"]
                    if broken_archives:
                        # Keep the Observation fact and exclude only the exact
                        # locators independently proved broken by the archive.
                        for row in view.get("observation_summary", ()):
                            if "raw_output_refs" in row:
                                row["raw_output_refs"] = [
                                    raw for raw in row["raw_output_refs"]
                                    if (row["observation_id"], raw["stream"], raw["digest"]) not in broken_archives
                                ]
                        if "retained_spans" in view:
                            view["retained_spans"] = [
                                span for span in view["retained_spans"] if
                                (span["observation_id"], span["stream"], span["blob_digest"]) not in broken_archives
                            ]
                    if not initial and previous and not current_projection:
                        if removal_feedback is not None:
                            removal_ack = removal_feedback(tuple(loads(row["content"]) for row in previous[1:]))
                            if removal_ack is not None:
                                view["topology_mutation_feedback"] = removal_ack[0]
                        # The prior pair may paraphrase or name now-unauthorized sources.
                        # An actual, typed integrity error is safe fresh Host feedback,
                        # not a redacted replay, receipt, or new observation.
                        issue = next((
                            state[0]["code"] for _, state in pending_tool_deliveries
                            if state[0].get("status") == "REJECTED"
                            and state[0].get("code") in _ARCHIVE_INTEGRITY_CODES
                        ), integrity_failure)
                        if issue is not None:
                            current["context_pack"]["archive_integrity_feedback"] = {
                                "status": "REJECTED", "code": issue,
                            }
                    current["context_pack"] = suppress_delivered_fact_duplicates(
                        current["context_pack"], *(result for _, _, result in entries),
                    )

                    # A fresh catalog or window may be confirmed only after this send.
                    # Show the existing counter when this exchange actually repeats material.
                    if no_progress and not terminal and entries and all(
                        outcome.get("status") in {"ALREADY_IN_CONTEXT", "REUSED_QUERY", "REUSED"}
                        for _, _, outcome in entries
                    ):
                        current["investigation_feedback"] = (
                            f"Repeated material. Rounds without confirmed progress: {no_progress} "
                            f"of {MAX_NO_PROGRESS}. Investigation ends at the limit."
                        )
                    if discovery_paused and not terminal:
                        current["investigation_feedback"] = (
                            "Repeated structure submissions did not add knowledge. "
                            "Continue with observations or share sourced findings and unresolved gaps."
                        )
                    include_connections = initial

                    def encode(windows: list[dict]) -> list[dict]:
                        view_topology = current["context_pack"].get("topology", {})
                        if include_connections and (groups := _device_connections(view_topology)):
                            view_topology["device_connections"] = groups
                        else:
                            view_topology.pop("device_connections", None)
                        if terminal:
                            current["remaining_resources"] = remaining_resources()
                        if windows:
                            current["evidence_working_set"] = windows
                        else:
                            current.pop("evidence_working_set", None)
                        for message, content, _ in entries:
                            message["content"] = dumps(agent.project_payload(content), ensure_ascii=False)
                        for message, content in parser_disclosures:
                            message["content"] = dumps(agent.project_payload(content), ensure_ascii=False)
                        projected[-1]["content"] = dumps(agent.project_payload(current), ensure_ascii=False)
                        return projected

                    if include_connections and not fits(encode([])):
                        include_connections = False
                    if not fits(encode([])):
                        # Discovery hints are optional; do not enlarge the model or raw-text budget.
                        for _, content in parser_disclosures:
                            content.pop("committed_parser_updates", None)
                        slices = current["context_pack"].get("knowledge_slices", [])
                        while slices and not fits(encode([])):
                            slices.pop(0)  # Skill sessions project in LRU order.
                    # The complete authorized rows are in relevance order. Only
                    # give up rows under measured wire pressure, not a byte guess.
                    # In particular, expanded background cannot starve an explicit
                    # restore or a fresh tool delivery from this same response.
                    graph = current["context_pack"].get("topology", {})
                    originals = {k: tuple(graph.get(k, ())) for k in ("edges", "nodes")}
                    omitted = {k: graph.get("omitted_" + k, 0) for k in originals}
                    associations = tuple(graph.get("reference_associations", ()))
                    omitted_associations = graph.get("omitted_reference_associations", 0)

                    def show_associations(count):
                        anchors = {edge["id"] for edge in graph.get("edges", ())}
                        rows = [row for row in associations[:count] if row["report_ref"] in anchors]
                        if rows:
                            graph["reference_associations"] = rows
                        else:
                            graph.pop("reference_associations", None)
                        count_omitted = omitted_associations + len(associations) - len(rows)
                        if count_omitted:
                            graph["omitted_reference_associations"] = count_omitted
                        else:
                            graph.pop("omitted_reference_associations", None)
                    immediate = {(w.get("observation_id"), w.get("stream"), w.get("start_byte"))
                                 for _, _, body in entries for w in body.get("windows", ())}

                    def choose_graph(windows: list[dict]) -> bool:
                        nonlocal include_connections
                        if fits(encode(windows)):
                            return True
                        if include_connections:
                            include_connections = False
                            if fits(encode(windows)):
                                return True
                        if not research_topology or (windows and not any(
                            (w.get("observation_id"), w.get("stream"), w.get("start_byte"))
                            in immediate for w in windows
                        )):
                            # The new optional association view may not displace
                            # otherwise fitting evidence in an ordinary bounded pass.
                            shown = len(graph.get("reference_associations", ()))
                            if shown:
                                show_associations(0)
                                if fits(encode(windows)):
                                    return True
                                show_associations(shown)
                            return False
                        before = {k: graph.get(k, []) for k in originals}
                        def show(key, count):
                            graph[key] = list(originals[key][:count])
                            graph["omitted_" + key] = omitted[key] + len(originals[key]) - count
                            if key == "edges":
                                show_associations(len(associations))
                        # Keep each edge as a whole (including typed endpoints).
                        for key in ("nodes", "edges"):
                            count = len(graph.get(key, ()))
                            if not count:
                                continue
                            show(key, 0)
                            if fits(encode(windows)):
                                low, high = 0, count
                                while low < high:
                                    mid = (low + high + 1) // 2
                                    show(key, mid)
                                    if fits(encode(windows)):
                                        low = mid
                                    else:
                                        high = mid - 1
                                show(key, low)
                                return True
                        # Matching groups are optional views; they cannot block an
                        # otherwise admissible request. Never send an orphan association.
                        show_associations(0)
                        if fits(encode(windows)):
                            return True
                        for key, rows in before.items():
                            show(key, len(rows))
                        show_associations(len(associations))
                        return False

                    if research_topology:
                        choose_graph([])
                    if access is None:
                        return encode([])
                    windows = access.select_working_set(
                        [result for _, _, result in entries],
                        fits=choose_graph, current_stdout_only=terminal,
                    )
                    if initial and not terminal and validate_handoff is not None and task_message is not None:
                        question = loads(task_message["content"]).get("original_user_task")
                        card = _handoff_evidence_card(windows, question)
                        if card:
                            view = current["context_pack"]
                            view["current_delivery_for_assigned_question"] = card
                            rendered = encode(windows)
                            if fits(rendered):
                                return rendered
                            # The optional card may not displace already-selected evidence.
                            view.pop("current_delivery_for_assigned_question")
                    return encode(windows)

                def dispatch(current: dict, tool_results: tuple[dict, ...], invocation: str) -> None:
                    if trigger is not None:
                        audit("scoping_return_only_dispatched", {
                            "invocation": invocation, "round": calls,
                            **current["termination"],
                            "remaining_resources": current["remaining_resources"],
                            "remaining_resources_basis": current["remaining_resources_basis"],
                        })
                    if access:
                        access.dispatch_working_set(
                            invocation, current.get("evidence_working_set", []),
                            feedbacks=[row for row in (
                                *(result.get("evidence_access_feedback") for result in tool_results),
                            ) if isinstance(row, dict)],
                        )

                def confirm(current: dict, tool_results: tuple[dict, ...], invocation: str) -> None:
                    nonlocal coverage_changes, topology_confirmations, restored_folded
                    if confirm_directed_wire is not None:
                        confirm_directed_wire(current, invocation)
                    wire = current.get("context_pack", {})
                    batch = [row["evidence_access_feedback"] for row in tool_results
                             if isinstance(row.get("evidence_access_feedback"), dict)]
                    if access:
                        windows = current.get("evidence_working_set", [])
                        refs = access.confirm_working_set(invocation, windows)
                        # A committed change already counted at execution. Remember
                        # Workbench rows so an explore echo cannot count them again.
                        access.confirm_topology_versions(wire.get("topology") or {})
                        access.topology_progress(wire.get("topology") or {}, confirm=True)
                        for ref in refs:
                            receipt = access.confirmed_stdout_receipt(ref)
                            if receipt is not None:
                                key = (
                                    material_identity(receipt.observation_id), receipt.stream,
                                    receipt.blob_digest,
                                )
                                previous = confirmed_coverage.get(key, [])
                                ranges = [(start, end) for start, end in previous]
                                ranges.append((receipt.start, receipt.end))
                                merged = EvidenceAccess.merge_ranges(ranges)
                                if merged != previous:
                                    confirmed_coverage[key] = merged
                                    coverage_changes += 1
                        for row in batch:
                            if (
                                initial and row.get("status") == "OK"
                                and row.get("operation") == "query_topology"
                                and row.get("mode") == "LIST_COMMANDS"
                            ):
                                confirmed_catalog_entries.update(
                                    (row["device"], command) for command in row.get("commands", ())
                                )
                            if row.get("operation") == "query_topology" and access.topology_progress(row):
                                topology_confirmations += 1
                            if row.get("operation") == "restore":
                                restored_folded |= any(
                                    any(a <= start < end <= b for a, b in row.get("previously_delivered_ranges", ()))
                                    and not any(a <= start < end <= b for a, b in row.get("visible_ranges", ()))
                                    for start, end in row.get("ranges_in_this_request", ())
                                )
                            access.delivered(row, invocation)
                    sent_evidence = {row["evidence_id"]: row["fact"] for row in wire.get("evidence_summary", [])
                                     if row.get("fact")}
                    retrieved.update(
                        row.evidence_id for row in context.evidence_summary
                        if row.evidence_id in sent_evidence
                        and row.active and row.epoch_match is EpochMatch.MATCH
                        and row.fact.get("kind") != "raw_cli"
                        and (row.fact.get("kind") != VRP_TOPOLOGY_FACT
                             or sent_evidence[row.evidence_id] == row.fact)
                    )
                    for sent in batch:
                        normalized = sent.get("normalized_evidence")
                        if (
                            isinstance(normalized, dict) and normalized.get("fact")
                            and normalized["fact"].get("kind") != "raw_cli"
                            and sent.get("active") is True and sent.get("epoch_match") == "MATCH"
                            and (normalized["fact"].get("kind") != VRP_TOPOLOGY_FACT or access is not None
                                 and access.confirmed_topology_fact(normalized["evidence_id"], normalized["fact"]))
                        ):
                            retrieved.add(normalized["evidence_id"])
                    for ref in retrieved:
                        confirmed_material.add(("fact", material_identity(ref)))
                    evidence_delivered(retrieved)
                    topology_refs = {
                        item["id"] for group in ("nodes", "edges")
                        for item in wire.get("topology", {}).get(group, ()) if "id" in item
                    }
                    for item in batch:
                        for group in ("nodes", "edges", "devices"):
                            topology_refs.update(
                                row["id"] for row in item.get(group, ()) if "id" in row
                            )
                        for key in ("node", "edge"):
                            row = item.get(key)
                            if isinstance(row, dict) and "id" in row:
                                topology_refs.add(row["id"])
                    topology_delivered(topology_refs)
                    sent_knowledge = {
                        knowledge_refs[key] for item in wire.get("knowledge_slices", ())
                        if (key := (item["skill_id"], item["section_id"], item["content_digest"]))
                        in knowledge_refs
                    }
                    new_knowledge = sent_knowledge - confirmed_knowledge
                    if new_knowledge:
                        confirmed_knowledge.update(new_knowledge)
                        audit("scoping_knowledge_delivered", {
                            "invocation": invocation,
                            "knowledge_refs": sorted(new_knowledge),
                        })
                        knowledge_delivered(new_knowledge)

                def retry(wire: object, attempt: int) -> object:
                    nonlocal invocation, terminal, trigger
                    left = available(BudgetResource.LLM_CALL)
                    if left <= 0 or terminal or time_left() <= 0:
                        raise ModelCallFailed("SCOPING_MODEL_BUDGET")
                    try:
                        check_retry()
                    except (ContractViolation, PermissionDenied) as exc:
                        raise ModelCallFailed("SCOPING_RETRY_CONTEXT_CHANGED") from exc
                    latest = pack()
                    if any(getattr(latest, field) != getattr(context, field) for field in (
                        "task_constraints", "investigation_scope", "target_epochs",
                        "authorized_investigation", "observation_summary", "evidence_summary",
                        "retained_spans", "topology", "knowledge_slices",
                    )):
                        raise ModelCallFailed("SCOPING_RETRY_CONTEXT_CHANGED")
                    assert isinstance(wire, list)
                    invocation = f"{delegation_id}:{calls}:retry:{attempt}"
                    delivery.invocation = invocation
                    user_message = loads(wire[-1]["content"])
                    user_message["remaining_resources"] = remaining_resources()
                    if left == 1:
                        terminal = True
                        trigger = "MODEL_BUDGET"
                        start_handoff()
                        if handoff_deadline is not None:
                            turn_timeout.reschedule(loop.time() + time_left())
                        tools[:] = scoping_native_tools(terminal_availability, initial_handoff=initial and validate_handoff is not None, directed_report=directed_payload is not None)
                        user_message.pop("investigation_feedback", None)
                        user_message.get("context_pack", {}).pop("current_delivery_for_assigned_question", None)
                        user_message.update(_return_only_input(trigger, directed=directed_payload is not None))
                    return [*wire[:-1], {**wire[-1], "content": dumps(user_message, ensure_ascii=False)}]

                def validate_material(current: dict, results: tuple[dict, ...]) -> None:
                    if validate_directed_wire is not None:
                        validate_directed_wire(current)
                    if access is not None:
                        access.authorize_wire(current, results)

                delivery = ModelDelivery(
                    SCOPING_ROLE, invocation, confirm, retry=retry, max_retries=_SCOPING_MAX_RETRIES,
                    charge=charge_model_call, prepare=prepare, on_dispatch=dispatch,
                    on_release=(getattr(access, "release_projection", None) if access else None),
                    authorize_wire=check_retry, annotate=getattr(access, "annotate_wire", None),
                    validate_material=validate_material,
                    actor=actor, history=None if initial else tuple(delegated_history),
                    current_tool_ids=current_ids, current_assistant_index=current_assistant_index,
                    authorize_current=authorize_current if previous else None,
                    on_response=receive_response, on_sent=on_sent,
                    validate_history=validate_history if initial else None,
                )
                tools = scoping_native_tools(
                    terminal_availability if terminal else availability,
                    initial_handoff=initial and validate_handoff is not None, directed_report=directed_payload is not None,
                )
                managed = agent.manages_model_delivery
                if not managed:
                    if not initial:
                        wire = delivery.prepare_native_current(wire)
                    wire = prepare(wire, lambda _: True)
                    wire = delivery.render(wire)
                    delivery.check_wire_authority(wire)
                    delivery.record_wire(wire)
                    delivery.dispatch(wire)
                assistant = await invoke_with_delivery(
                    agent.propose_tools(wire, tools), delivery, wire, managed=managed, native=True,
                )
                pending_tool_deliveries = []
                pending_hints = []
                if initial:
                    if messages:
                        prior_assistant, *_ = messages
                        history.append(prior_assistant)
                        for sent in sent_batch:
                            previous = loads(sent["content"])
                            feedback = previous.get("evidence_access_feedback")
                            if isinstance(feedback, dict) and (
                                "ranges_in_this_request" in feedback or feedback.get("operation") == "query_topology"
                            ):
                                # Actual initial send is retained in the private audit.
                                # Keep its factual outcome, but label delivery details as past.
                                feedback["delivery_context"] = "HISTORICAL_REQUEST"
                                if associations := feedback.pop("reference_associations", ()):
                                    # A derived candidate view is not a replayable current proof.
                                    # Retain the historical negative outcome against its original
                                    # referenced report, but never replay old candidate endpoints
                                    # as current authority. The complete sent result is archived.
                                    reports = {row["id"] for row in feedback.get("references", ())}
                                    negatives = [
                                        row["report_ref"] for row in associations
                                        if row["match_status"] == "NO_VISIBLE_MATCH" and row["report_ref"] in reports
                                    ]
                                    if negatives:
                                        feedback["historical_no_visible_match_for"] = negatives
                                    feedback["association_details"] = "USE_CURRENT_TOPOLOGY"
                                sent = {**sent, "content": dumps(previous, ensure_ascii=False)}
                            history.append(sent)
                    if sent_authority is not None:
                        history_authority.append(sent_authority)
                elif previous and previous_invocation:
                    replay_sources = dict(previous_sources)
                    if sent_exchange and bind_delegated_history is not None:
                        replay_sources["delivery", previous_invocation] = bind_delegated_history(
                            {"history_assistant": sent_exchange[0]},
                            tuple(loads(row["content"]) for row in sent_exchange[1:]), note_archive_failure,
                        )
                    dependencies[previous_invocation] = replay_sources
                    delegated_history.append(NativeHistoryBatch(
                        previous_invocation, sent_exchange or previous,
                        (lambda sources=replay_sources: verify_sources(sources)) if sent_exchange else None,
                        actor=actor,
                    ))
                if received is None:
                    receive_response(assistant)
                assistant = deepcopy(received)
                messages = []
                producing_invocation = invocation
                calls_in_response = tool_calls(assistant)
                messages.append(assistant)
                exposed = exposed_tools(tools)
                try:
                    names = tuple(call["function"]["name"] for call in calls_in_response)
                    endings = names.count(terminal_tool)
                    updates = sum(name == "structure_update" for name in names)
                    actions = len(names) - updates - endings
                    if terminal and names != (terminal_tool,):
                        raise tool_failure(
                            "SCOPING_RETURN_ONLY", "tool_calls",
                            f"Call {terminal_tool} once with committed knowledge and remaining gaps.",
                        )
                    if (updates > _SCOPING_BATCH_UPDATES or endings > _SCOPING_BATCH_HANDOFFS
                            or actions > _SCOPING_BATCH_INDEPENDENT_ACTIONS):
                        raise tool_failure(
                            "SCOPING_BATCH_CONFLICT", "tool_calls",
                            "Use one knowledge write and up to four independent actions, "
                            "or one end decision with an optional knowledge write.",
                        )
                except ModelCallFailed as exc:
                    if initial:
                        rejection = rejected_exchange(
                            "Previous Scoping actions.", assistant, calls_in_response, exc,
                        )[1:]
                        originals = {call["id"]: call for call in calls_in_response}
                        for projected, result in zip(rejection[0]["tool_calls"], rejection[1:], strict=True):
                            if projected["function"]["arguments"] != originals[projected["id"]]["function"]["arguments"]:
                                result["content"] = dumps({
                                    **loads(result["content"]), "arguments_projection": "SIZE_LIMIT",
                                })
                            add_result(result, invocation)
                        assistant["tool_calls"] = rejection[0]["tool_calls"]
                    else:
                        for call in calls_in_response:
                            add_result(tool_result(call["id"], error_result(
                                exc, tool=call["function"]["name"],
                            )), invocation)
                    batch_issue = error_result(exc)
                    if any(name == "structure_update" for name in names):
                        batch_issue["knowledge_committed"] = False
                    audit("scoping_turn", {"round": calls, "status": "REJECTED", "reason": batch_issue})
                    for call in calls_in_response:
                        audit("scoping_tool_result", {
                            "invocation": invocation, "tool_call_id": call["id"],
                            "status": "REJECTED", "code": exc.code,
                        })
                    calls_in_response = []
        except (TimeoutError, ContractViolation, PermissionDenied) as exc:
            code = str(exc).partition(":")[0]
            return None, (
                "SCOPING_DEADLINE" if isinstance(exc, TimeoutError) or code == "EVIDENCE_ACCESS_DEADLINE"
                else code
            ), calls, trigger
        except BudgetExceeded:
            return None, "SCOPING_MODEL_BUDGET", calls, trigger
        except ModelCallFailed as exc:
            if str(exc) == "LLM_CASE_DEADLINE":
                return None, "SCOPING_DEADLINE", calls, trigger
            if (
                initial and not terminal and exc.code == "TOOL_CALL_REQUIRED"
                and received and isinstance(received.get("content"), str) and received["content"].strip()
                and not received.get("refusal") and received.get("tool_calls") in (None, [])
                and available(BudgetResource.LLM_CALL) > 0 and time_left() > 0
            ):
                # Keep the original response in the private archive. It has no
                # tool call to pair and conveys no formal knowledge to the recipient.
                producing_invocation = None
                correction = error_result(exc)
                audit("scoping_turn", {"round": calls, "status": "REJECTED", "reason": correction})
                continue
            if initial:
                audit("scoping_interaction_stopped", {
                    "invocation": invocation, "round": calls, "code": exc.code,
                    "stage": exc.stage, "assistant_received": received is not None,
                })
                return None, exc.code, calls, trigger
            if not str(exc).startswith("INVALID_MODEL_OUTPUT:"):
                return None, exc.code, calls, trigger
            # No new action can be paired to a protocol-invalid response.
            # Keep the archived proposal, not a fabricated or sanitized reply.
            messages = []
            producing_invocation = None
            pending_tool_deliveries = []
            pending_hints = []
            if access:
                access.discard_feedback()
            batch_issue = _scoping_issue(
                "SCOPING_INVALID_MODEL_OUTPUT",
                reason=str(exc),
                detail=list(exc.detail) if exc.detail else [],
            )
            audit("scoping_turn", {"round": calls, "status": "REJECTED", "reason": batch_issue})
        if record_failure:
            return None, "SCOPING_INTERACTION_RECORD_FAILED", calls, trigger
        hard_stop = None
        update_issue = None
        discovery_key = None
        correction = batch_issue
        mechanical_error = batch_issue is not None
        ending = any(call['function']['name'] == terminal_tool for call in calls_in_response)
        # Validate each action once against current authority. Updates precede the
        # end decision, while evidence reads are bound to the pre-response snapshot.
        for tool_call in sorted(
            calls_in_response, key=lambda call: (
                0 if call["function"]["name"] == "structure_update"
                else 2 if call["function"]["name"] == terminal_tool else 1
            ),
        ):
            if record_failure:
                break
            name = tool_call["function"]["name"]
            tool_id = tool_call["id"]
            if hard_stop is None:
                try:
                    if time_left() <= 0:
                        raise ContractViolation("SCOPING_DEADLINE")
                    check_retry()
                except (ContractViolation, PermissionDenied, BudgetExceeded) as exc:
                    hard_stop = str(exc)
            if hard_stop or (
                ending and name not in {"structure_update", terminal_tool}
            ):
                code = hard_stop or "SCOPING_RETURN_BATCH_ACTION_REJECTED"
                add_result(tool_result(tool_id, {"status": "REJECTED", "code": code}), invocation)
                audit("scoping_tool_result", {
                    "invocation": invocation, "tool_call_id": tool_id,
                    "status": "REJECTED", "code": code,
                })
                continue
            operations = (
                current_read_operations() if current_read_operations is not None
                else context.authorized_investigation.get("network_read_operations_by_device", {})
            )
            reads_left = available(BudgetResource.NETWORK_READ)
            accesses_left = available(BudgetResource.EVIDENCE_ACCESS) if access else 0
            availability = ScopingToolAvailability(
                device_operations={name: frozenset(op for op in ops if op != "READ_CLI")
                                   for name, ops in operations.items() if ops},
                network_reads_available=True,
                topology_update_available=prepare_assertions is not None and not discovery_paused,
                cli_available=any("READ_CLI" in ops for ops in operations.values()),
                cli_devices=frozenset(name for name, ops in operations.items() if "READ_CLI" in ops),
                evidence_available=access is not None, skills_available=True,
                relations_available=bool(access and getattr(access, "relations", None) is not None),
            )
            progress = False
            feedback = None
            evidence_feedback = None
            auto_state = None
            observation_id = None
            read_recorded = False
            reused_read = None
            arguments = None
            handoff_feedback = {}
            try:
                _, arguments = tool_arguments(
                    tool_call, exposed, allow_trailing_comma=False,
                    resolve_material=None if name == "structure_update" or (
                        name == "handoff" and prepare_initial_handoff is not None
                    ) else delivery.resolve_material,
                    audit=lambda data: audit("native_tool_arguments", {
                        "invocation": invocation, **data,
                    }),
                )
                if name == "structure_update":
                    # A new call ID, JSON key order or rewritten explanation does not change the discovery.
                    proposed = arguments.get("assertions")
                    if "removals" in arguments and delivery.resolve_material:
                        arguments = delivery.resolve_material(arguments)
                    if isinstance(proposed, list):
                        discovery_key = dumps([
                            {k: v for k, v in row.items() if k != "reason"} if isinstance(row, dict) else row
                            for row in proposed
                        ], sort_keys=True)
                if name == "handoff" and prepare_initial_handoff is not None:
                    try:
                        screened, handoff_feedback = prepare_initial_handoff(arguments, delivery.resolve_material)
                    except (ContractViolation, PermissionDenied) as exc:
                        screened = None
                        handoff_feedback = _scoping_issue(str(exc))
                    if screened is None:
                        feedback = {"status": "REJECTED", "stage": "HOST_ADMISSION", **handoff_feedback}
                        add_result(tool_result(tool_id, feedback), invocation)
                        audit("scoping_tool_result", {
                            "invocation": invocation, "tool_call_id": tool_id, **feedback,
                        })
                        continue
                    arguments = screened
                turn = scoping_native_action(
                    name, arguments, availability,
                    initial_handoff=initial and validate_handoff is not None, directed_report=directed_payload is not None,
                )
                if isinstance(turn, ScopingInspectEvidence):
                    request = turn.request.root
                    refs = tuple(getattr(request, "observation_ids", ()))
                    raw_only = request.operation in {"search", "restore"}
                    if (
                        name == "look" and reference_snapshot is not None and access is not None
                        and (access.allow_text or not raw_only)
                        and any(ref not in reference_snapshot for ref in refs)
                    ):
                        raise tool_failure(
                            "SCOPING_MATERIAL_NOT_AVAILABLE", "request",
                            "Use material already available before this response.",
                        )
                    if (cursor := getattr(request, "cursor", None)) and cursor not in cursor_snapshot:
                        raise tool_failure(
                            "EVIDENCE_CURSOR_MISMATCH", "request.cursor",
                            "Use a cursor from a previous response.",
                        )
            except (ValidationError, ValueError) as exc:
                mechanical_error = True
                schema = next((tool["function"]["parameters"] for tool in tools
                               if tool["function"]["name"] == name), {})
                failure = (
                    exc if isinstance(exc, ModelCallFailed)
                    else argument_failure(exc, schema) if isinstance(exc, ValidationError)
                    else tool_failure("TOOL_NOT_ADMITTED", "$", "Check current Scoping permissions.",
                                      stage="HOST_ADMISSION")
                )
                feedback = error_result(failure, tool=name)
                if name == "structure_update":
                    if not isinstance(arguments, dict) or "removals" not in arguments or initial:
                        if discovery_key is None:
                            discovery_key = "invalid envelope"
                        feedback["assertions_executed"] = 0
                        items = arguments.get("assertions") if isinstance(arguments, dict) else None
                        if isinstance(items, list):
                            count = len(items)
                            feedback.update(assertions_supplied=count, min_assertions=1,
                                            max_assertions=MAX_STRUCTURAL_ASSERTIONS)
                            if count > MAX_STRUCTURAL_ASSERTIONS:
                                feedback["next_step"] = f"Split into calls of 1–{MAX_STRUCTURAL_ASSERTIONS} assertions."
                            elif count == 0:
                                feedback["next_step"] = "Supply at least one assertion."
                    else:
                        _removal_rejected(feedback)
                    update_issue = feedback
                if failure.code == "TOOL_ARGUMENTS_TOO_LARGE":
                    # Retain the provider's call ID without replaying the rejected oversized arguments.
                    tool_call["function"] = {**tool_call["function"], "arguments": "{}"}
                    if initial:
                        feedback["arguments_projection"] = "SIZE_LIMIT"
                add_result(tool_result(tool_id, feedback), invocation)
                audit("scoping_turn", {"round": calls, "status": "REJECTED", "reason": feedback})
                audit("scoping_tool_result", {
                    "invocation": invocation, "tool_call_id": tool_id,
                    "status": "REJECTED", "code": failure.code,
                })
                continue
            action = turn.kind
            parser_updates = None
            raw_room = access.raw_turn_capacity() if access else None
            unavailable_resource = None
            if action == "INSPECT_EVIDENCE" and accesses_left == 0:
                unavailable_resource = BudgetResource.EVIDENCE_ACCESS
            elif raw_room == 0 and access and access.allow_text and (
                isinstance(turn, ScopingInspectEvidence)
                and turn.request.operation in {"restore", "search"}
            ):
                unavailable_resource = BudgetResource.MODEL_RAW_BYTES
            if unavailable_resource is not None:
                feedback = skip_budget(invocation, tool_id, unavailable_resource)
                continue
            if isinstance(turn, ScopingStructuralAssertions):
                assert prepare_assertions is not None
                outcomes: list[StructuralAssertionOutcome] = []
                # Reserve room conceptually before any business writes. These are
                # conservative ceilings for bounded emitted results, not new quota.
                count = len(turn.assertions)
                binding = {"delegation_id": delegation_id, "invocation": invocation, "round": calls}
                if initial:
                    room = agent.scoping_interaction_room(max_records=max_archive_records)
                    bounded = scoping_assertion_private_bound(binding, tool_id, count)
                    fits = bounded is not None and (room is None or (
                        (room[0] is None or room[0] >= count + 1) and room[1] >= bounded
                    ))
                else:
                    fits = delegated_archive is not None and delegated_archive.can_record_discovery(
                        binding, tool_id, count,
                    )
                if not fits:
                    audit("scoping_tool_result", {
                        "invocation": invocation, "tool_call_id": tool_id,
                        "status": "NOT_EXECUTED", "code": "SCOPING_INTERACTION_RECORD_FAILED",
                    })
                    return None, "SCOPING_INTERACTION_RECORD_FAILED", calls, trigger
                try:
                    submit_item = prepare_assertions(frozenset(retrieved), invocation, tool_id)
                except (ContractViolation, PermissionDenied, BudgetExceeded, SQLiteError, OSError):
                    audit("scoping_tool_result", {
                        "invocation": invocation, "tool_call_id": tool_id, "status": "NOT_EXECUTED",
                    })
                    return None, "SCOPING_ASSERTION_CONTEXT_FAILED", calls, trigger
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
                        mechanical_error = True
                        result = StructuralAssertionOutcome(
                            index=index, outcome="INVALID_ARGUMENTS", code=exc.code,
                            field_path=f"basis_refs[{basis_index}]" if basis_index is not None else "basis_refs",
                            detail=exc.detail[0]["message"],
                        )
                    except ValueError as exc:
                        mechanical_error = True
                        result = _invalid_assertion(index, exc)
                    else:
                        try:
                            # The pass registers committed refs before this separate
                            # private record append. The SQLite commit is authoritative.
                            actual = submit_item(item, index)
                            # A raw capture locator has no citation authority.
                            # Suggest only windows from that same observation
                            # actually presented in this request; never substitute.
                            if actual.get("code") == "STRUCTURAL_SOURCE_UNAVAILABLE" and (
                                match := fullmatch(r"basis_refs\[(\d+)\]", str(actual.get("field_path")))
                            ) and delivery.resolve_material and (
                                rendered := delivery.rendered_workbench()
                            ) is not None:
                                from anthill.diagnosis.agents.workbench import material_ranges

                                wrong = item.basis_refs[int(match[1])]
                                observation = (wrong[3:-8] if wrong.startswith("ev:obs:")
                                               and wrong.endswith(":raw-cli") else wrong)
                                if observation.startswith("obs:"):
                                    candidates = []
                                    for row in material_ranges(rendered):
                                        ref, citation = row.get("ref"), row.get("evidence_ref")
                                        if (not isinstance(ref, str)
                                                or not isinstance(citation, str)
                                                or not fullmatch(r"E[0-9]+", citation)
                                                or row.get("stream") != "stdout"):
                                            continue
                                        resolved = delivery.resolve_material({"observation_id": ref})
                                        if resolved["observation_id"] == observation:
                                            candidates.append(citation)
                                    if candidates:
                                        shown = ", ".join(dict.fromkeys(candidates[:3]))
                                        actual["detail"] = (
                                            "This observation lookup reference is not citable. For the same observation, "
                                            f"choose the delivered window that covers your claim: {shown}."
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
                            result = _assertion_rejection(index, safe_code)
                        except (SQLiteError, OSError):
                            hard_stop = "SCOPING_ASSERTION_COMMIT_FAILED"
                            stopped_item = "SYSTEM_FAILURE"
                            break
                    committed_knowledge |= bool(result.changes)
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
                    return None, hard_stop, calls, trigger
                passed = sum(row.outcome in {"WRITTEN", "ALREADY_EXISTS"} for row in outcomes)
                status = ("COMPLETED" if passed == count else
                          "PARTIAL" if passed or any(row.outcome == "PARTIAL" for row in outcomes)
                          else "REJECTED")
                try:
                    aggregate = structural_assertion_result(status, outcomes)
                except (ValidationError, ValueError):
                    return None, "SCOPING_INTERACTION_RECORD_FAILED", calls, trigger
                add_result(tool_result(tool_id, aggregate), invocation)
                if record_failure:
                    return None, "SCOPING_INTERACTION_RECORD_FAILED", calls, trigger
                audit("scoping_tool_result", {
                    "invocation": invocation, "tool_call_id": tool_id, "status": status,
                    "committed_items": sum(bool(row.changes) for row in outcomes),
                })
                if status != "COMPLETED":
                    update_issue = {"code": "SCOPING_ASSERTIONS_NOT_ALL_COMMITTED", "status": status}
                continue
            if action == "REMOVE_TOPOLOGY":
                assert not initial and remove is not None
                try:
                    receipt = remove(turn, retrieved)
                except ReferenceIssue as exc:
                    mechanical_error = True
                    feedback = {"stage": "HOST_ADMISSION", **exc.feedback()}
                    _removal_rejected(feedback)
                    update_issue = feedback
                except (ContractViolation, PermissionDenied, BudgetExceeded, ValidationError, SQLiteError) as exc:
                    reason = (
                        str(exc) if isinstance(exc, (ContractViolation, BudgetExceeded, PermissionDenied))
                        else "TOPOLOGY_COMMIT_REJECTED"
                    )
                    code, _, path = reason.partition(" at ")
                    if not path:
                        code, _, path = reason.partition(": ")
                    path = path.partition(": ")[0]
                    feedback = _scoping_issue(
                        code, reason=reason, **({"field_path": path} if path else {})
                    )
                    if isinstance(exc, BudgetExceeded):
                        feedback.setdefault("field_path", "$")
                        resource = _EVIDENCE_BUDGET_ERRORS.get(code)
                        if resource is not None and access is not None:
                            feedback.update(resource=resource.value, available=access.available(resource))
                    _removal_rejected(feedback)
                    update_issue = feedback
                    if isinstance(exc, SQLiteError):
                        hard_stop = "TOPOLOGY_COMMIT_REJECTED"
                else:
                    committed_knowledge |= receipt["status"] == "COMMITTED"
                    add_result(tool_result(tool_id, receipt), invocation)
                    audit("scoping_tool_result", {
                        "invocation": invocation, "tool_call_id": tool_id, "status": receipt["status"],
                    })
                    continue
            elif action == "RETURN_RESULT":
                if isinstance(turn, (InitialScopingHandoff, DirectedScopingReturn)):
                    assert validate_handoff is not None
                    try:
                        validate_handoff(
                            turn, invocation, tool_id,
                            tuple(history_authority) if initial else tuple(response_sources.values()),
                        )
                    except (ContractViolation, PermissionDenied, ReferenceIssue) as exc:
                        feedback = exc.feedback() if isinstance(exc, ReferenceIssue) else _scoping_issue(str(exc))
                        add_result(tool_result(tool_id, {"status": "REJECTED", **feedback}), invocation)
                        audit("scoping_tool_result", {
                            "invocation": invocation, "tool_call_id": tool_id, "status": "REJECTED",
                            "code": feedback["code"],
                        })
                        continue
                    verdict = {"status": "PARTIAL_ADMISSION" if handoff_feedback else "VALIDATED",
                               **handoff_feedback}
                    add_result(tool_result(tool_id, verdict), invocation)
                    if handoff_feedback:
                        audit("scoping_tool_result", {
                            "invocation": invocation, "tool_call_id": tool_id, **verdict,
                        })
                    if record_failure:
                        return None, "SCOPING_INTERACTION_RECORD_FAILED", calls, trigger
                    return turn, "RETURN_RESULT_ASSISTED" if terminal else "RETURN_RESULT", calls, trigger
                if update_issue is not None and not (
                    turn.use_committed_only and turn.sufficiency == "PARTIAL" and turn.summary is None
                ):
                    feedback = _scoping_issue(
                        "TOPOLOGY_CORRECTION_REQUIRED",
                        reason=(
                            "Some assertions did not succeed; earlier writes were not undone. "
                            if initial else "The update was not saved. "
                        ) + "For a partial handoff, set use_committed_only=true and put remaining gaps "
                            "in unresolved or limitations instead of summary.",
                    )
                    add_result(tool_result(tool_id, {"status": "REJECTED", **feedback}), invocation)
                    audit("scoping_tool_result", {
                        "invocation": invocation, "tool_call_id": tool_id, "status": "REJECTED",
                        "code": feedback["code"],
                    })
                    continue
                if update_issue is not None:
                    turn = turn.model_copy(update={
                        "limitations": (*turn.limitations, (
                            "SAME_BATCH_ASSERTIONS_NOT_ALL_COMMITTED" if initial
                            else "SAME_BATCH_TOPOLOGY_UPDATE_REJECTED"
                        )),
                    })
                add_result(tool_result(tool_id, {"status": "ACCEPTED"}), invocation)
                if record_failure:
                    return None, "SCOPING_INTERACTION_RECORD_FAILED", calls, trigger
                audit("scoping_tool_result", {
                    "invocation": invocation, "tool_call_id": tool_id, "status": "ACCEPTED",
                })
                audit("scoping_turn", {
                    "round": calls, "action": action, "status": "ACCEPTED",
                    "committed_only": turn.use_committed_only,
                    "handoff_mode": "HOST_ASSISTED_RETURN" if terminal else "AUTONOMOUS_RETURN",
                    **({"rejected_update": update_issue["code"]} if update_issue is not None else {}),
                })
                return turn, "RETURN_RESULT_ASSISTED" if terminal else "RETURN_RESULT", calls, trigger
            elif isinstance(turn, ScopingInspectEvidence):
                if access is None:
                    feedback = _scoping_issue("EVIDENCE_ACCESS_UNAVAILABLE")
                elif accesses_left == 0:
                    feedback = _scoping_issue("SCOPING_EVIDENCE_ACCESS_LIMIT")
                else:
                    progress = access.execute(
                        EvidenceAction(turn.request.root), tool_call=(invocation, tool_id),
                        raw_capacity=raw_room,
                    )
                    rejection = access.rejection_code
                    if not rejection and turn.request.operation == "query_topology":
                        query = turn.request.root
                        if (ref := query.relation_ref or query.node_ref) is not None:
                            named_topology(ref)
                    feedback = None if rejection is None else _scoping_issue(rejection)
                    state = access.detach_feedback()
                    if rejection and (resource := _EVIDENCE_BUDGET_ERRORS.get(rejection)):
                        feedback = skip_budget(invocation, tool_id, resource)
                        continue
                    if state is not None:
                        evidence_feedback = agent.project_payload(state[0])
                        if isinstance(evidence_feedback, dict):
                            auto_state = (evidence_feedback, *state[1:])
            elif action == "LOAD_SKILL":
                proposal = SkillLoadProposal.model_validate(turn.model_dump(exclude={"kind"}))
                progress, feedback = load_skill(proposal)
                if isinstance(feedback, str):
                    feedback = _scoping_issue(feedback)
            else:
                proposal_type = CliReadProposal if action == "READ_CLI" else DiagnosisReadProposal
                proposal = proposal_type.model_validate(turn.model_dump(exclude={"kind"}))
                try:
                    read_result = await read(proposal, reads_left != 0)
                    progress, feedback = read_result[:2]
                    observation_id = read_result[2] if len(read_result) > 2 else None
                    parser_updates = read_result[3] if len(read_result) > 3 else None
                    reused_read = read_result[4] if len(read_result) > 4 else None
                    new_observation |= progress and not reused_read and feedback is None and observation_id is not None
                except TimeoutError:
                    hard_stop = "SCOPING_DEADLINE"
                    feedback = _scoping_issue(hard_stop)
                except (ContractViolation, PermissionDenied, BudgetExceeded, SQLiteError) as exc:
                    if isinstance(exc, SQLiteError):
                        code = "SCOPING_READ_COMMIT_FAILED"
                        hard_stop = code
                    else:
                        code = str(exc).partition(":")[0]
                    feedback = _scoping_issue(code)
                if _issue_code(feedback) == "RAW_OUTPUT_ARCHIVE_FAILED":
                    hard_stop = "RAW_OUTPUT_ARCHIVE_FAILED"
                if initial or delegated_archive is not None:
                    # The network transaction is done. Record its own outcome
                    # before prepare/auto-restore can fail or change visibility.
                    record_result(tool_result(tool_id, {
                        "status": "rejected" if feedback else "executed",
                        "feedback": feedback,
                        **({"observation_id": observation_id} if observation_id else {}),
                        **({"read_reused": reused_read} if reused_read is not None else {}),
                        **({"committed_parser_updates": parser_updates} if parser_updates else {}),
                    }), invocation)
                    read_recorded = True
                    if record_failure:
                        break
                evidence_feedback = None
                if feedback is None and access is not None and observation_id:
                    hint = access.archived_stdout_hint(observation_id, include_incomplete=True)
                    if hint is not None:
                        evidence_feedback = {"status": "AVAILABLE", "archive": hint}
                        if raw_room and accesses_left != 0:
                            request = EvidenceAction.model_validate({
                                "operation": "restore", "observation_ids": [observation_id],
                                "stream": "stdout",
                            })
                            access.execute(
                                request, raw_capacity=(
                                    min(raw_room, MAX_WINDOW_BYTES) if parser_updates else raw_room
                                ),
                            )
                            state = access.detach_feedback()
                            if state is not None:
                                evidence_feedback = agent.project_payload({
                                    **state[0], "archive": hint,
                                    "_projection_source": "TOOL_RESULT" if progress else "ACCESS",
                                })
                                if isinstance(evidence_feedback, dict):
                                    auto_state = (evidence_feedback, *state[1:])
                        else:
                            resource = (
                                BudgetResource.EVIDENCE_ACCESS if accesses_left == 0
                                else BudgetResource.MODEL_RAW_BYTES
                            )
                            evidence_feedback.update(
                                code="SKIPPED_BUDGET_EXHAUSTED", resource=resource.value,
                            )
            message = {
                "role": "tool", "tool_call_id": tool_id,
                "content": dumps(agent.project_payload({"status": "rejected" if feedback else "executed",
                                  "feedback": feedback,
                                  **({"knowledge_committed": False} if name == "structure_update" and feedback else {}),
                                  **({"observation_id": observation_id} if observation_id else {}),
                                  **({"read_reused": reused_read} if reused_read is not None else {}),
                                  **({"committed_parser_updates": parser_updates} if parser_updates else {}),
                                  **({"evidence_access_feedback": evidence_feedback}
                                     if evidence_feedback is not None and auto_state is None else {})}), ensure_ascii=False),
            }
            add_result(message, invocation, auto_state[0] if auto_state is not None else None,
                       recorded=read_recorded)
            if auto_state is not None:
                pending_tool_deliveries.append((tool_id, auto_state))
            elif evidence_feedback is not None and observation_id:
                pending_hints.append((message, observation_id))
            audit("scoping_turn", {
                "round": calls, "action": action, "status": "REJECTED" if feedback else "EXECUTED",
                "reason": feedback, "progress": progress, "progress_basis": "ACTION_RESULT",
            })
            audit("scoping_tool_result", {
                "invocation": invocation, "tool_call_id": tool_id,
                "status": "REJECTED" if feedback else "EXECUTED", "code": _issue_code(feedback),
            })
        if record_failure:
            return None, "SCOPING_INTERACTION_RECORD_FAILED", calls, trigger
        if hard_stop:
            return None, hard_stop, calls, trigger
        if messages:
            # Terminal feedback is ordered by the response, not the execution scheduler.
            # Repeated IDs were refused before execution; do not invent missing results.
            source = messages[0]
            results = {item["tool_call_id"]: item for item in messages[1:]}
            ids = [call["id"] for call in source["tool_calls"]]
            if set(ids) != results.keys():
                return None, "TOOL_RESULT_CORRELATION_INVALID", calls, trigger
            messages = [source, *(results[call_id] for call_id in ids)]
        sources = [name for name, changed in (
            ("DELIVERED_FACT", len(confirmed_material) != material_count),
            ("DELIVERED_RAW", coverage_changes != coverage_before),
            ("DELIVERED_TOPOLOGY", topology_confirmations != topology_before),
            ("DELIVERED_COMMAND_CATALOG", len(confirmed_catalog_entries) != catalog_before),
            ("DELIVERED_SKILL", len(confirmed_knowledge) != knowledge_count),
            ("COMMITTED_OBSERVATION", new_observation),
            ("COMMITTED_TOPOLOGY", semantic_state() != state_before),
        ) if changed]
        effect = "RESET" if sources else "FREEZE" if restored_folded or mechanical_error else "INCREMENT"
        # Independent correction limit. Mechanical errors still freeze investigation progress.
        if sources:
            rejected_updates.clear()
        elif update_issue is not None and discovery_key is not None:
            rejected_updates[discovery_key] = rejected_updates.get(discovery_key, 0) + 1
        if effect == "RESET":
            no_progress = 0
        elif effect == "INCREMENT":
            no_progress += 1
        audit("scoping_turn", {
            "round": calls, "no_progress": no_progress, "progress": bool(sources),
            "progress_effect": effect, "progress_basis": sources or [name for name, present in (
                ("RESTORED_FOLDED_RAW", restored_folded), ("MECHANICAL_REJECTION", mechanical_error),
            ) if present],
        })
        if trigger is not None:
            return None, f"SCOPING_{trigger}", calls, trigger


def build_scoping_result(
    *,
    delegation_id: str,
    goal: ScopingGoal,
    returned: ScopingReturnResult | InitialScopingHandoff | DirectedScopingReturn | None,
    stop_reason: str,
    model_calls: int,
    case_revision: int,
    scope_revision: int,
    topology_refs: tuple[str, ...],
    observation_operations: dict[str, str],
    new_evidence: tuple[str, ...],
    new_spans: tuple[str, ...],
    budget_used: dict[str, int],
    allow_raw: bool,
    local_access_available: bool,
    read_limitations: tuple[str, ...] = (),
    relevant_topology: bool = False,
    research_topology: bool = False,
    delivered_material: bool = False,
    return_trigger: ScopingReturnTrigger | None = None,
) -> ScopingResult:
    references = tuple(dict.fromkeys(topology_refs))
    spans = tuple(dict.fromkeys(new_spans))
    evidence = tuple(dict.fromkeys(new_evidence))
    observations = tuple(observation_operations)
    material = bool(relevant_topology or references or (returned is not None and delivered_material))
    legacy = returned if isinstance(returned, ScopingReturnResult) else None
    answered = relevant_topology and (
        isinstance(returned, InitialScopingHandoff) and returned.handoff_readiness == "SUFFICIENT"
        or legacy is not None and legacy.sufficiency == "SUFFICIENT" and not legacy.unresolved
    )
    return ScopingResult(
        delegation_id=delegation_id, goal=goal,
        outcome=(
            "ANSWERED" if answered
            else "PARTIAL" if material
            else "BLOCKED"
        ),
        stop_reason=stop_reason, return_trigger=return_trigger, case_revision=case_revision,
        scope_revision=scope_revision,
        model_calls=model_calls,
        physical_reads=budget_used.get(BudgetResource.NETWORK_READ.value, 0),
        evidence_accesses=budget_used.get(BudgetResource.EVIDENCE_ACCESS.value, 0),
        budget_used=budget_used,
        observation_refs=observations, evidence_refs=evidence, span_refs=spans,
        topology_refs=references if research_topology else references[:RESULT_RELATION_LIMIT],
    )
