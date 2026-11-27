"""Output contract for a Hypothesis Verification Subagent planner."""

import json

from anthill.contracts.goals import VerificationPlanProposal
from anthill.verification.predicates import PredicateRegistry


def build_verification_plan_prompt(
    predicates: PredicateRegistry, *, include_output_schema: bool = True
) -> str:
    """Build the planner instructions using the current predicate registry.

    **每条注册项是一个 `(谓词, 对象类型)` 组合**

    提示按组合逐条展开，而不是按谓词名聚合。同一个 `EXISTS` 作用在 `BGP_ROUTE` 与
    `ROUTE_MAP_ENTRY` 上是两条独立条目——它们的证据规则完全不同（路由表覆盖 vs
    配置节覆盖）。聚合写法会让 Agent 以为"凡是对象都能用同一套证据规则"。

    条目按 `(谓词名, 对象类型)` 排序且由注册表动态生成，不维护第二份手写矩阵；
    因此新增一条 spec 就自动出现在提示里，顺序可复现。
    """
    supported = [
        {
            "predicate": spec.name.value,
            "object_type": spec.subject_type.value,
            "args": spec.args_model.model_json_schema(),
            "identity": predicates.identity_schema(spec.subject_type),
        }
        for spec in predicates.specifications
    ]
    return "\n".join(
        (
            "You receive a VerificationGoal and Host-authorized investigation context.",
            "This Goal may be a formal registered proposition, an open natural-language "
            "proposition without a registered Predicate, or a hybrid of both.",
            "Use the formal claims channel ONLY for registered (predicate, object_type) pairs "
            "listed below. Never force-fit an unmatched open proposition into an unrelated "
            "registered predicate or fabricate a fake AtomicClaim.",
            "Use the parallel assessments channel (AssessmentProposal) for open evidence "
            "assessments when no registered Predicate or Checker covers the proposition, or "
            "to record grounded local premise judgments alongside formal claims.",
            "A missing Predicate or Checker does NOT mean existing field evidence is valueless.",
            "Every local SUPPORTED or REFUTED assessment MUST cite real field materials in "
            "span_refs, evidence_refs, finding_refs, or grounded interpretation_refs. "
            "Domain knowledge (knowledge_refs / Skills) is NOT field evidence and cannot alone "
            "support a field judgment.",
            "A local premise judgment does NOT mean the overall causal Hypothesis is supported "
            "or that the Goal is formally answered. Preserve explicit limitations, unknowns, "
            "and competing explanations (RIVAL_EXPLANATION).",
            "Each entry is one (predicate, object type) pair: the same predicate "
            "on a different object type has different evidence rules and may need a different "
            "checker. Do not assume a predicate registered for one type works on another.",
            "Use complete object identities. If a peer, VRID, VRF, or other key is unknown, "
            "describe the discovery in discovery_intent.",
            "Explain role and relevance for each claim. "
            "Use addresses_refs only for assigned hypothesis, critical unknown, or causal "
            "link refs. Omit it if none applies.",
            "DECISIVE describes expected diagnostic value and carries no verification status.",
            "Return proposal JSON only. Never generate or overwrite authoritative TruthValue, "
            "VerificationFinding, evidence IDs, overall_assessment, execution approvals, "
            "or raw CLI commands.",
            "ObjectRef identity values are strings, including decimal identifiers; "
            "investigation target selectors retain their declared numeric types.",
            "Revise rejected claims using Host feedback and the current registry.",
            "Use requires_true only for a genuine execution prerequisite on an earlier "
            "Host-issued obligation in this assignment. It requires a current TRUE finding.",
            "Suggest retries only through retry_obligation_refs for a reported timeout. "
            "The Host authorizes a bounded retry. It does not accept proposed lifecycle states.",
            "Use stopping_rationale alone when proposing a stop. The upper-layer Host decides.",
            "Registered predicate and argument schemas",
            json.dumps(supported, sort_keys=True),
            *(
                ("Required output JSON Schema",
                 json.dumps(VerificationPlanProposal.model_json_schema(), sort_keys=True))
                if include_output_schema else ()
            ),
        )
    )
