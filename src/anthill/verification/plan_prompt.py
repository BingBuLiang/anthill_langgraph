"""Output contract for a Hypothesis Verification Subagent planner."""

import json

from anthill.contracts.goals import VerificationPlanProposal
from anthill.verification.predicates import PredicateRegistry


def build_verification_plan_prompt(predicates: PredicateRegistry) -> str:
    """Build the planner instructions using the current predicate registry."""
    supported = {
        spec.name.value: {
            "object_types": sorted(subject.value for subject in spec.subject_types),
            "args": spec.args_model.model_json_schema(),
        }
        for spec in predicates.specifications
    }
    return "\n".join(
        (
            "You receive a VerificationGoal and Host-authorized investigation context.",
            "Propose the next batch of AtomicClaims worth checking for the assigned goal_id.",
            "Use the registered predicates, object types, and argument schemas below.",
            "Use complete object identities. If a peer, VRID, VRF, or other key is unknown, "
            "describe the discovery in discovery_intent.",
            "Explain role and relevance for each claim. "
            "Use addresses_refs for applicable goal refs.",
            "DECISIVE describes expected diagnostic value and carries no verification status.",
            "Return proposal JSON only. Omit Findings, evidence IDs, claim truth, "
            "execution approvals, and raw CLI commands.",
            "Revise rejected claims using Host feedback and the current registry.",
            "Use stopping_rationale alone when proposing a stop. The upper-layer Host decides.",
            "Registered predicate and argument schemas",
            json.dumps(supported, sort_keys=True),
            "Required output JSON Schema",
            json.dumps(VerificationPlanProposal.model_json_schema(), sort_keys=True),
        )
    )
