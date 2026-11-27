"""Output contract for a Hypothesis Verification Subagent planner."""

import json

from anthill.contracts.goals import VerificationTurnProposal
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
            "Return one action object with one action.kind. The Host supplies task identity. "
            "Use EVALUATE with claims, assessments, or both. Each candidate follows its own "
            "admission path. Cite only Findings already available in the current context.",
            "Use EVALUATE claims ONLY for registered (predicate, object_type) pairs "
            "listed below. Never force-fit an unmatched open proposition into an unrelated "
            "registered predicate or fabricate a fake AtomicClaim.",
            "Use EVALUATE assessments (AssessmentProposal) for open evidence "
            "assessments when no registered Predicate or Checker covers the proposition, or "
            "to record grounded local premise judgments alongside formal claims.",
            "A missing Predicate or Checker does NOT prevent autonomous field investigation. "
            "Prefer existing current observations and evidence. Use READ_NETWORK for the "
            "listed structured operations and READ_CLI for permitted platform show commands. "
            "Supply the query and purpose in action.request. Choose action.investigation_refs from "
            "progress.investigation.gap_refs. Explain the read purpose, the action.material_gap in "
            "available material, and action.expected_outcomes with at least two distinct "
            "observations "
            "and their corresponding decision impacts. Prioritize evidence that could change "
            "a necessary premise, blocking conflict, material rival, or required witness. "
            "Reuse exact current observations for a new premise or material window. "
            "A fresh repeat needs action.request.refresh_reason and action.sampling_intent "
            "(TIME_SERIES, STATE_CHANGE "
            "or CONFLICT). Describe the concrete temporal comparison or outstanding conflict. "
            "Use LOAD_SKILL for applicable catalog sections, and INSPECT_EVIDENCE for bounded "
            "windows, selection, and retention. Use only your own delivered receipts.",
            "Use the assigned assessment_tier and causal_scope for the plan and the assigned "
            "assessment_scope as each premise's conclusion_scope. Give local premises concrete "
            "statements. For a direct factual or relational judgment copy the assigned goal "
            "statement or exact assessment_conjunct. Explain the relation endpoints and scope in "
            "coverage_explanation. Preserve premise identity when revising a judgment.",
            "Record missing evidence as UNRESOLVED, including necessary facts, structural "
            "relationships, mechanism conditions and the mechanism witness. A witness must "
            "explain evidence of the mechanism actually operating on the target at the relevant "
            "time. Conditions or Skill knowledge do not establish that it occurred.",
            "For a supported witness set witness_kind, cite actual event or distinguishing "
            "observations, explain coverage and alignment, and link earlier STRUCTURAL and "
            "MECHANISM_CONDITION premise IDs for that branch. Primary cause additionally needs "
            "relative_contribution and comparative field evidence.",
            "Keep global NECESSARY premises separate from SUFFICIENT_BRANCH members. Use the same "
            "alternative_group for members of one branch, and only earlier premise IDs for "
            "requires_premise_refs. Preserve premises with conflicting evidence.",
            "Classify material rivals as DEFEATER, ALTERNATIVE or CO_CONTRIBUTOR relative to the "
            "goal. Record their disposition and evidence or explain why they remain unresolved. "
            "Coexisting causes are compatible with a local actual contribution.",
            "Use coverage_explanation with field references for WEAKENED or MAY_COEXIST. "
            "Preserve rival identity. A narrower claim needs a separate linked goal.",
            "For REFUTED, explain the relevant observation coverage. An empty result, failed "
            "command, search miss, or unobserved configuration field is not proof of absence. "
            "Set absence_domain when a judgment depends on absence and cite a matching "
            "closed-domain EvidenceRecord or exact terminal Finding. "
            "When citing a Finding, include its exact normalized AtomicClaim in finding_claim. "
            "Use formal auxiliary claims for local checks when allow_decisive_claims is false.",
            "Every local SUPPORTED or REFUTED assessment MUST cite real field materials in "
            "span_refs, evidence_refs, finding_refs, or grounded interpretation_refs. "
            "Domain knowledge (knowledge_refs / Skills) is NOT field evidence and cannot alone "
            "support a field judgment. Cite loaded knowledge by its canonical reference "
            "skill_id:section_id@skill_version# followed by the first 12 digest characters.",
            "The Host computes progress.agent_assessment from the applicable admitted material. "
            "Use its reason_codes, premise states, excluded assessments, witnesses and rivals "
            "to target evidence, investigate conflicts, or request a separate scoped goal. "
            "Formal verification and aggregate assessment have independent status and authority. "
            "When progress.investigation.assessment_stop is present, continue any remaining "
            "formal requirements through claims and authorized verification reads. "
            "Use feedback and consecutive_no_progress to avoid repeating failed actions. "
            "For STOP, action.reason should identify the unresolved gap and the observed limit "
            "or state that no further effective action was identified. "
            "EXCLUSIVITY_NOT_ESTABLISHED and INDEPENDENT_REPAIR_VERIFICATION_REQUIRED mark "
            "unsupported assurance strength. A narrower statement needs a new linked Goal.",
            "Each entry is one (predicate, object type) pair: the same predicate "
            "on a different object type has different evidence rules and may need a different "
            "checker. Do not assume a predicate registered for one type works on another.",
            "Use complete object identities. Use DISCOVER_BINDING with an authorized token "
            "from binding_discovery when a peer policy binding must be resolved.",
            "Explain role and relevance for each claim. "
            "Use addresses_refs only for assigned hypothesis, critical unknown, or causal "
            "link refs. Omit it if none applies.",
            "DECISIVE describes expected diagnostic value and carries no verification status.",
            "Return proposal JSON only. Never generate or overwrite authoritative TruthValue, "
            "VerificationFinding, evidence IDs, overall_assessment, execution approvals, "
            "or command permissions.",
            "ObjectRef identity values are strings, including decimal identifiers; "
            "investigation target selectors retain their declared numeric types.",
            "Revise rejected claims using Host feedback and the current registry.",
            "Use requires_true only for a genuine execution prerequisite on an earlier "
            "Host-issued obligation in this assignment. It requires a current TRUE finding.",
            "Use RETRY_OBLIGATION with action.obligation_refs from this assignment for a reported "
            "timeout. "
            "The Host authorizes a bounded retry. It does not accept proposed lifecycle states.",
            "STOP proposes an end to investigation. The Host determines completion and formal "
            "status.",
            "Registered predicate and argument schemas",
            json.dumps(supported, sort_keys=True),
            *(
                (
                    "Required output JSON Schema",
                    json.dumps(VerificationTurnProposal.model_json_schema(), sort_keys=True),
                )
                if include_output_schema
                else ()
            ),
        )
    )
