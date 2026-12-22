"""Conservative projection of the existing Host's trusted state.

Do not infer diagnostic semantics from arbitrary model prose, command menus,
or an unavailable observation. Raw capture bytes and fault-answer text do not
enter retrieval. One reviewed, positive-only reference-check binder is kept
separate from the general mechanism admission path.
"""

import re
from datetime import UTC, datetime
from hashlib import sha256
from json import dumps, loads

from anthill.case.records import current_epochs
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.evidence.capture import configuration_capture, is_configuration_source
from anthill.evidence.raw_outputs import MAX_CAPTURE_BYTES, OBSERVATION_WINDOW_BYTES
from anthill.evidence.read_reuse import observation_fresh
from anthill.host.budget import BudgetResource
from anthill.host.history import (
    GENERAL,
    SCOPING,
    VERIFIER,
    formal_request,
    material_delivered,
    source_revision,
)
from anthill.host.policy import authorized_stdout

from .admission import ReviewedMethod
from .models import Check, Hypothesis, Observation, Outcome, Role, Snapshot, Source, Truth

# Fixed ontology; query generation never copies untrusted names, payloads,
# topology notes, command output or arbitrary hypothesis prose into the index.
_FEATURE_TERMS = {
    "INTERFACE": "network interface",
    "VLAN": "vlan",
    "VLANIF": "vlan interface",
    "STP": "spanning tree",
    "ETH_TRUNK": "link aggregation",
    "STATIC_ROUTE": "static route",
    "OSPF": "ospf adjacency",
    "BGP": "bgp routing",
    "ISIS": "isis routing",
    "RIP": "rip routing",
    "ACL": "access control",
    "NAT": "network address translation",
    "SECURITY_POLICY": "security policy",
    "SECURITY_ZONE": "security zone",
    "ROUTE_POLICY": "route policy",
    "IP_PREFIX": "prefix list",
    "PBR": "routing policy",
    "VRRP": "redundancy protocol",
    "HRP": "redundancy protocol",
    "GRE": "gre tunnel",
    "IPSEC": "ipsec",
    "MPLS": "mpls",
    "VRF": "routing instance",
    "VXLAN": "vxlan",
    "EVPN": "evpn",
    "QOS": "quality of service",
    "DHCP": "dhcp",
    "DNS": "dns",
    "IPV6": "ipv6",
    "OSPFV3": "ospfv3",
}


def _digest(value):
    return sha256(dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _truth(candidate):
    # Only current, applicable full-mechanism reports already delivered to GDA.
    # Opposed independent reports must not silently remove the candidate.
    verdicts = {
        r.get("verdict")
        for r in candidate.get("reports", ())
        if r.get("applicable") is True and r.get("coverage") == "FULL_MECHANISM"
    }
    if verdicts == {"REFUTED"}:
        return Truth.REFUTED
    if verdicts == {"SUPPORTED"}:
        return Truth.SUPPORTED
    return Truth.ACTIVE


def _confirmed_captures(tx, case_id, actor, projection, assignment=""):
    """Only the actor's own current, actually delivered, projected raw source."""
    visible = set(projection.get("material_refs", ()))
    confirmed = material_delivered(tx, case_id, actor)
    rows = {}
    for pin in sorted(confirmed & visible):
        if pin.startswith("window:"):
            try:
                _, oid, start, end = pin.split(":")
                start, end = int(start), int(end)
            except ValueError:
                continue
        elif pin.startswith("E"):
            span = tx.span(case_id, pin)
            if not span or span.stream != "stdout":
                continue
            oid, start, end = span.observation_id, span.start_byte, span.end_byte
        else:
            continue
        source = tx.observation(case_id, oid)
        if (
            source is None
            or source.initiator != actor
            or (assignment and source.task_ref != assignment)
            or not authorized_stdout(tx.get(case_id), source)
            or not source.matches_epochs(current_epochs(tx, case_id))
            or not observation_fresh(source, datetime.now(UTC))
        ):
            continue
        stream = next((r for r in source.raw_output_refs if r.stream == "stdout"), None)
        if stream is None or not 0 <= start < end <= stream.captured_bytes:
            continue
        # No raw bytes read. Fingerprints use content digest and visible range,
        # so replaying the same immutable content under a new O ID is not progress.
        fingerprint = _digest([source.device, stream.digest, start, end])
        kind = "configuration capture" if is_configuration_source(source) else "network observation"
        rows[(source.device, fingerprint)] = (
            Observation(source.device, fingerprint, kind),
            source.observation_id,
            source.request.command if source.request else "",
            start,
            end,
        )
    return tuple(rows[k] for k in sorted(rows))


def _features(projection, captures):
    """Use only observed feature tags backed by the actor's visible capture."""
    known = {(o.object_id.upper(), oid) for o, oid, _, _, _ in captures}
    tags = set()
    for node in projection.get("topology", {}).get("nodes", ()):
        device = node.get("id", "").upper()
        for row in node.get("properties", {}).get("observed_features", ()):
            if (
                isinstance(row, dict)
                and row.get("basis") == "observed"
                and row.get("value") in _FEATURE_TERMS
                and any((device, ref) in known for ref in row.get("sources", ()))
            ):
                tags.add(_FEATURE_TERMS[row["value"]])
    return tuple(sorted(tags))


def _query(projection, captures):
    tags = _features(projection, captures)
    if tags:
        return " ".join(tags)
    # A generic query is legitimate prefetch, not an applicability assertion.
    return (
        "network configuration diagnosis"
        if any(row.observable == "configuration capture" for row, _, _, _, _ in captures)
        else "network diagnosis"
    )


def _topic_terms(values):
    """Role-local prose supplies only allowlisted search vocabulary, not facts."""
    aliases = {
        "route map": "route policy",
        "route policy": "route policy",
        "prefix list": "prefix list",
        "prefix-list": "prefix list",
        "socket exhaustion": "socket exhaustion",
        "udp socket": "udp socket",
        "packet loss": "packet loss",
        "congestion": "congestion",
        "latency": "latency",
        "link down": "link failure",
        **{term: term for term in _FEATURE_TERMS.values()},
        **{key.lower(): term for key, term in _FEATURE_TERMS.items()},
    }
    found = set()
    for value in values:
        if not isinstance(value, str):
            continue
        text = re.sub(r"[-_]", " ", value.lower())
        for term, label in aliases.items():
            if re.search(
                r"(?<![a-z0-9])" + re.escape(re.sub(r"[-_]", " ", term)) + r"(?![a-z0-9])", text
            ):
                found.add(label)
    return tuple(sorted(found))


def scoping_prefetch_query(tx, case_id, actor, context, menu, authorize):
    """Speculative retrieval candidate: no source or actor binding is granted."""
    row = tx.instances(case_id).get(actor)
    if (
        not row
        or row["capability"] != SCOPING
        or row["status"] != "RUNNING"
        or context.get("capability") != SCOPING
        or context.get("instance_handle") != actor
        or not authorize(tx, case_id, actor, "invoke", SCOPING)
    ):
        return None
    projection = context.get("projection", {})
    captures = _confirmed_captures(tx, case_id, actor, projection)
    terms = _topic_terms((context.get("task"),))
    return " ".join(terms) if terms else (_query(projection, captures) if captures else None)


# The only reviewed native exploration is a positive static declaration
# locator, not a mechanism refutation or independent HVA verdict.
_REFERENCE = "route-map-ipv4-prefix-list-reference"
_MECHANISM = "same-capture declaration presence"
_HEADER = re.compile(rb"route-map [A-Za-z0-9_.-]{1,64} (?:permit|deny) [0-9]{1,10}")
_MATCH = re.compile(rb"[ \t]+match ip address prefix-list ([A-Za-z0-9_.-]{1,64})[ \t]*")


def _reference_name(data):
    """One explicit IOS-like stanza reference, using complete lines only."""
    lines = data.split(b"\n")
    # A partial final line is not an accepted reference token.
    if not data.endswith(b"\n"):
        lines.pop()
    in_map = False
    names = set()
    for line in lines:
        line = line.rstrip(b"\r")
        if line and not line.startswith((b" ", b"\t")):
            in_map = _HEADER.fullmatch(line) is not None
        elif in_map and (match := _MATCH.fullmatch(line)):
            names.add(match.group(1).decode("ascii"))
    return next(iter(names)) if len(names) == 1 else None


def _search_budget(tx, case_id, size):
    # Search's exact native admission charges one access and an archive scan;
    # reserve enough for any returned text conservatively without charging here.
    _, ledger = tx.budget(case_id)
    return (
        ledger.available(BudgetResource.EVIDENCE_ACCESS) >= 1
        and ledger.available(BudgetResource.ARCHIVE_SCAN_BYTES) >= size
        and ledger.available(BudgetResource.MODEL_RAW_BYTES) >= size
    )


def _rcc_check(tx, case_id, actor, object_id, captures, menu, authorize, *, required_name=None):
    if not object_id or not any(
        item.get("function", {}).get("name") == "search_observations" for item in menu
    ):
        return None
    if not authorize(tx, case_id, actor, "dispatch", "search_observations"):
        return None
    candidates = set()
    for observation, oid, _, start, end in captures:
        if observation.object_id != object_id or start != 0 or end > OBSERVATION_WINDOW_BYTES:
            continue
        source = tx.observation(case_id, oid)
        if not is_configuration_source(source) or configuration_capture(source) is None:
            continue
        stream = next((r for r in source.raw_output_refs if r.stream == "stdout"), None)
        if (
            stream is None
            or stream.capture_complete is not True
            or stream.truncated
            or source.truncated
            or not 0 < stream.captured_bytes <= MAX_CAPTURE_BYTES
            or not _search_budget(tx, case_id, stream.captured_bytes)
        ):
            continue
        # Read only bytes this actor already received and which were validated
        # against the current authorized immutable source in _confirmed_captures.
        # This never sends raw bytes to retrieval or logs them.
        raw = (
            tx.raw_outputs(case_id)
            .read_range(
                stream.digest,
                stream.captured_bytes,
                start,
                end,
                observation_window=True,
            )
            .data
        )
        name = _reference_name(raw)
        if name and (required_name is None or name == required_name):
            args = dumps(
                {
                    "observations": [oid],
                    "query": "ip prefix-list " + name + " ",
                    "regex": False,
                    "ignore_case": False,
                    "page": 1,
                    "purpose": "Locate an exact IPv4 prefix-list declaration in this same capture.",
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            candidates.add(Check(object_id, "search_observations", args))
    return next(iter(candidates)) if len(candidates) == 1 else None


def _prior_search(tx, case_id, actor, check):
    expected = loads(check.argument)
    for reply, actions in tx.history(case_id, actor):
        for action in actions:
            if action.get("name") != "search_observations" or action.get("outcome") != "EXECUTED":
                continue
            try:
                args = loads(reply["tool_calls"][action["ordinal"]]["function"]["arguments"])
            except (ValueError, KeyError, IndexError, TypeError):
                continue
            if (
                args.get("observations") == expected["observations"]
                and args.get("query") == expected["query"]
                and args.get("regex", False) is False
                and args.get("ignore_case", False) is False
                and args.get("page", 1) == 1
            ):
                return True
    return False


# The explicit, canonical statement is not a semantic classifier. Arbitrary
# proposition prose stays untyped; a matching native fault target and the
# verifier's own exact reference receipt are also mandatory.
_DECLARATION = re.compile(
    r"IPv4 prefix-list ([A-Za-z0-9_.-]{1,64}) declaration is present in the captured configuration on ([A-Za-z0-9_.:-]{1,128})\.?"
)


def _unlinked_observations(tx, case_id, actor, projection, captures, hypotheses):
    """Proxy for absent recorded linkage, not a semantic explanation judgment.

    Only a complete exposed native graph with exact active targets is usable.
    A missing/withheld graph, unavailable dependency, raw window without an
    admitted evidence pin, or ambiguous reference leaves coverage unknown.
    """
    graph = projection.get("cognition", {})
    if (
        not all(key in graph for key in ("nodes", "relations", "unavailable_dependencies_of"))
        or graph["unavailable_dependencies_of"]
    ):
        return ()
    live = {h.ref for h in hypotheses if h.status != Truth.REFUTED}
    nodes = {node.get("version_ref") for node in graph["nodes"]}
    if not live <= nodes:
        return ()
    edges = {}
    for edge in graph["relations"]:
        if edge.get("relation") not in {"GROUNDS", "SUPPORTS", "REFUTES"}:
            continue
        source, target = edge.get("source", {}), edge.get("target", {})

        def pin(binding):
            ref, version = binding.get("ref"), binding.get("version")
            if not isinstance(ref, str) or version is None:
                return None
            return ref if ref.startswith("E") and version == ref else f"{ref}@{version}"

        left, right = pin(source), pin(target)
        # Topology links need not carry a cognition version; don't infer absent
        # evidence linkage where its source is an unprojected topology pin.
        if right is None:
            return ()
        if left is None:
            return ()
        edges.setdefault(right, set()).add(left)
    related = set(live)
    work = list(live)
    while work:
        new = edges.get(work.pop(), set()) - related
        related.update(new)
        work.extend(new)
    captured = {oid: obs for obs, oid, _, _, _ in captures}
    confirmed = material_delivered(tx, case_id, actor)
    visible = set(projection.get("material_refs", ()))
    current_evidence = {
        row.get("version_ref")
        for row in projection.get("evidence_index", ())
        if row.get("referenceable") is True
    }
    unlinked = set()
    for ref in (confirmed & visible & current_evidence) - related:
        if not isinstance(ref, str) or not ref.startswith("E"):
            continue
        span = tx.span(case_id, ref)
        if span and span.observation_id in captured:
            # The user-facing assertion is intentionally only "unlinked".
            unlinked.add("unlinked observation:" + captured[span.observation_id].fingerprint)
    return tuple(sorted(unlinked))


def _assigned_reference(node, object_id):
    if not object_id or not isinstance(node, dict):
        return None
    targets = node.get("fault_targets", ())
    if (
        len(targets) != 1
        or not isinstance(targets[0], str)
        or targets[0].upper() != object_id.upper()
    ):
        return None
    mechanism = node.get("mechanism")
    match = _DECLARATION.fullmatch(mechanism) if isinstance(mechanism, str) else None
    return match.group(1) if match and match.group(2).upper() == object_id.upper() else None


def _bind_rcc(state):
    matches = tuple(
        c
        for c in state.authorized_checks
        if c.object_id == state.object_id and c.capability == "search_observations"
    )
    return matches[0] if len(matches) == 1 else None


def snapshot_from_host(tx, case_id, actor, context, menu, authorize):
    """Build a scoped snapshot, never fabricate typed prediction/coverage facts.

    This revision's graph records free-text mechanisms and relation/receipt
    authority, but no source-reviewed typed expected outcome or coverage object.
    Consequently `uncovered`, mechanism tags, and exact legal Check signatures
    remain absent unless a separate source-specific positive binder qualifies.
    A read_cli/search_observations menu alone never grants exact permission.
    """
    try:
        instance = tx.instances(case_id).get(actor)
        if not instance or instance["status"] != "RUNNING":
            return None
        capability = instance["capability"]
        if (
            capability not in (GENERAL, VERIFIER)
            or context.get("capability") != capability
            or context.get("instance_handle") != actor
            or not authorize(tx, case_id, actor, "invoke", capability)
        ):
            return None
        projection = context.get("projection", {})
        role = Role.GDA if capability == GENERAL else Role.HVA
        assignment, subject = "", ""
        assigned_node = None
        conflicting = False
        if role == Role.HVA:
            assignment = tx.active_request(case_id, actor)
            if not assignment or assignment not in context.get("inbound", ()):
                return None
            parties = tx.relations(case_id).get(assignment)
            if not parties or parties[1] != actor:
                return None
            subject = formal_request(tx, case_id, assignment)
            if not subject or subject in projection.get("unavailable_targets", ()):
                return None
            nodes = projection.get("cognition", {}).get("nodes", ())
            assigned_node = next((row for row in nodes if row.get("version_ref") == subject), None)
            if assigned_node is None:
                return None
            hypotheses = (Hypothesis(subject, Truth.ACTIVE),)
        else:
            hypotheses = tuple(
                sorted(
                    (
                        Hypothesis(row["version_ref"], _truth(row))
                        for row in projection.get("diagnostic_hypotheses", ())
                        if isinstance(row.get("version_ref"), str)
                    ),
                    key=lambda h: h.ref,
                )
            )
            conflicting = any(
                r.get("verdict") == "REFUTED"
                and r.get("applicable") is True
                and r.get("coverage") == "FULL_MECHANISM"
                for row in projection.get("diagnostic_hypotheses", ())
                for r in row.get("reports", ())
            )
        captures = _confirmed_captures(tx, case_id, actor, projection, assignment)
        observations = tuple(o for o, _, _, _, _ in captures)
        # No guessed object binding across multiple device captures.
        devices = {o.object_id for o in observations}
        object_id = next(iter(devices)) if len(devices) == 1 else ""
        # Recorded CLI requests are actual performed checks, not permission to re-read.
        completed = tuple(
            sorted(
                {Check(o.object_id, "read_cli", cmd) for o, _, cmd, _, _ in captures if cmd},
                key=lambda c: (c.object_id, c.capability, c.argument),
            )
        )
        checks = ()
        required_name = _assigned_reference(assigned_node, object_id) if role == Role.HVA else None
        if role == Role.GDA or required_name is not None:
            check = _rcc_check(
                tx,
                case_id,
                actor,
                object_id,
                captures,
                menu,
                authorize,
                required_name=required_name,
            )
            if check is not None:
                checks = (check,)
                relation_digest = _digest(
                    [
                        loads(check.argument)["query"],
                        sorted(o.fingerprint for o in observations if o.object_id == object_id),
                    ]
                )
                observations += (Observation(object_id, relation_digest, _REFERENCE),)
                if role == Role.HVA:
                    hypotheses = (Hypothesis(subject, Truth.ACTIVE, mechanism=_MECHANISM),)
                if _prior_search(tx, case_id, actor, check):
                    completed += (check,)
        uncovered = (
            _unlinked_observations(tx, case_id, actor, projection, captures, hypotheses)
            if role == Role.GDA
            else ()
        )
        # Response count changes only for a committed decision, not a re-fit,
        # preparing another attempt or the invocation audit itself.
        response_count = sum(1 for _ in tx.actor_events(case_id, actor, kinds=("response",)))
        rev = _digest(
            [
                source_revision(tx, case_id),
                actor,
                assignment,
                subject,
                response_count,
                [(o.object_id, o.fingerprint, o.observable) for o in observations],
                [(h.ref, h.status.value, h.mechanism) for h in hypotheses],
                uncovered,
                conflicting,
                [(c.object_id, c.capability, c.argument) for c in checks],
                [(c.object_id, c.capability, c.argument) for c in completed],
            ]
        )
        if role == Role.HVA:
            texts = tuple(
                row.get("mechanism")
                for row in projection.get("cognition", {}).get("nodes", ())
                if row.get("version_ref") == subject
            )
        else:
            refs = {h.ref for h in hypotheses}
            texts = (
                context.get("task"),
                *context.get("reported_symptoms", {}).values(),
                *(
                    row.get("mechanism")
                    for row in projection.get("cognition", {}).get("nodes", ())
                    if row.get("version_ref") in refs
                ),
            )
        topics = _topic_terms(texts)
        role_query = " ".join(sorted(set(topics) | set(_features(projection, captures))))
        query = (
            "route map|prefix list|import policy && reference|referenced|defined|specification"
            if checks and role == Role.GDA
            else (
                "route map|prefix list && reference|referenced|defined"
                if checks
                else (role_query or _query(projection, captures))
            )
        )
        return Snapshot(
            case_id=case_id,
            role=role,
            actor=actor,
            revision=rev,
            query=query,
            assignment=assignment,
            subject=subject,
            object_id=object_id,
            observations=observations,
            hypotheses=hypotheses,
            completed_checks=completed,
            authorized_checks=checks,
            uncovered=uncovered,
            conflicting=conflicting,
            validation_pending=True,
        )
    except (ContractViolation, DomainError, PermissionDenied, KeyError, TypeError, ValueError):
        # No safe snapshot means no suggestion, not a diagnosis failure.
        return None


def reviewed_methods():
    """Two checked adjacent anchors for one positive-only declaration locator.

    Rcc static-reference checking motivates finding an exact declaration.
    In this runtime a search miss remains UNKNOWN. HVA may use it only for an
    explicitly declared and exact matching presence proposition.
    """
    document = "74eab103a4ac8218d25238f70133bb64401bfe8a572718374370d10c5712ae99"
    anchors = (
        Source(
            document,
            31225,
            "3d7f5d1fadf61f3464ba0bd3011e98717c789c2bff4ebd5f0ea3c6b008889c75",
            8,
            33,
        ),
        Source(
            document,
            31224,
            "e4d7100bda9b3500b72857c7de1e852941b40ce8e70dd2965892b0ea7014ed16",
            8,
            31,
        ),
    )
    return tuple(
        ReviewedMethod(
            "rcc-exact-declaration-presence",
            source,
            frozenset({Role.GDA, Role.HVA}),
            frozenset({_REFERENCE}),
            "search_observations",
            _MECHANISM,
            (
                (_MECHANISM, frozenset({Outcome.SUPPORT, Outcome.UNKNOWN})),
                ("not:" + _MECHANISM, frozenset({Outcome.UNKNOWN})),
            ),
            "Read an exact active declaration line; confirms presence in this capture only.",
            "No negative conclusion from a missing or partial search result.",
            "No match, ambiguous declaration, incomplete coverage or denied read remains UNKNOWN.",
            _bind_rcc,
            exploration_only=True,
            supportive_only=True,
        )
        for source in anchors
    )
