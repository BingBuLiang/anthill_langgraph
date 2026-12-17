"""Seal byte-checked, positive local interface facts. This is not a causal evaluator."""
from hashlib import sha256

from anthill.contracts.enums import EvidenceOrigin
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.observations import ObservationRecord
from anthill.network.raw_outputs import RawOutputError, RawOutputStore
from anthill.network.vrp_topology import (
    FACT, PARSER_VERSION, SEMANTIC_VERSION, parse_vrp_topology, vrp_facts, vrp_stdout,
)

# This first adapter deliberately excludes configuration files and cross-device inferences.
_LOCAL_TABLES = frozenset({"display interface brief", "display ip interface brief"})
_MAX_FACTS = 32


def seal_interface_facts(
    case_id: str, observation: ObservationRecord, raw_record: EvidenceRecord, archive: RawOutputStore,
) -> tuple[EvidenceRecord, ...]:
    """Reproduce each admitted row from its immutable source; never expose source text."""
    raw = vrp_stdout(observation)
    request = observation.request
    if (
        raw is None or request is None or request.args.get("command") not in _LOCAL_TABLES
        or case_id != observation.case_id or raw_record.case_id != observation.case_id
        or raw_record.observation_id != observation.observation_id
        or raw_record.evidence_id != f"ev:{observation.observation_id}:raw-cli"
    ):
        return ()
    try:
        # vrp_stdout caps the one host-local source independently of all model budgets.
        data = archive.read_capture(raw.digest, raw.captured_bytes, account=lambda _: None)
    except RawOutputError:
        return ()
    command = request.args["command"]
    decoded = tuple(parse_vrp_topology(observation.device, command, data))
    claimed = vrp_facts(observation)
    if not decoded or set(f.model_dump_json() for f in claimed.values()) != {f.model_dump_json() for f in decoded}:
        return ()
    records = []
    for ref, fact in list(claimed.items())[:_MAX_FACTS]:
        if fact.object.object_type != "INTERFACE" or fact.configured or fact.interface is not None:
            continue
        subject = sha256(fact.object.model_dump_json().encode()).hexdigest()
        records.append(raw_record.model_copy(update={
            "evidence_id": ref, "subject_key": f"reported-interface:{command}:{subject}",
            "parser_version": PARSER_VERSION, "semantic_model_version": SEMANTIC_VERSION,
            "origin": EvidenceOrigin.OBSERVED_STATE,
            "fact": {**fact.model_dump(mode="json"), "kind": FACT, "stdout_digest": raw.digest},
        }))
    return tuple(records)
