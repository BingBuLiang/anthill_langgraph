"""Require complete evidence for the stated collection scope."""

from collections.abc import Callable

from anthill.contracts.errors import ContractViolation
from anthill.evidence.observation_records import ObservationRecord
from anthill.evidence.records import EvidenceRecord
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT


def require_removal_coverage(
    material_roots: dict[str, tuple[str, ...]], field: str, *,
    evidence: dict[str, EvidenceRecord], observed: dict[str, ObservationRecord],
    stdout_coverage: Callable | None,
) -> None:
    """A partial fact or any undelivered stdout hole cannot support a retraction."""
    for material_ref in sorted(material_roots):
        record = evidence.get(material_ref)
        if record is not None and (
            record.fact.get("kind") == VRP_TOPOLOGY_FACT or record.coverage.completeness != "COMPLETE"
        ):
            raise ContractViolation(f"TOPOLOGY_REMOVAL_REQUIRES_COMPLETE_MATERIAL at {field}")
        for root in material_roots[material_ref]:
            observation = observed[root]
            stdout = next((ref for ref in observation.raw_output_refs if ref.stream == "stdout"), None)
            if observation.truncated or (stdout and (stdout.truncated or not stdout.capture_complete)):
                raise ContractViolation(f"TOPOLOGY_REMOVAL_REQUIRES_COMPLETE_MATERIAL at {field}")
            if not material_ref.startswith("ev:"):
                if not stdout:
                    raise ContractViolation(f"TOPOLOGY_REMOVAL_REQUIRES_COMPLETE_MATERIAL at {field}")
                coverage = stdout_coverage(root, expected_digest=stdout.digest) if stdout_coverage else None
                if coverage is None or coverage["unread_ranges"]:
                    raise ContractViolation(f"TOPOLOGY_REMOVAL_REQUIRES_DELIVERED_COVERAGE at {field}")
