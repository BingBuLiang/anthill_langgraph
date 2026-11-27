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
            "A missing Predicate or Checker does NOT prevent autonomous field investigation. "
            "Prefer existing current observations and evidence. Use read_network for the "
            "listed structured operations and read_cli for permitted platform show commands. "
            "Select one action per turn. Use investigation_refs from progress.admitted_assessments "
            "and explain the evidence needed for the selected premises in the read purpose. "
            "Use load_skill for applicable catalog sections, and inspect_evidence for bounded "
            "windows, selection, and retention. Use only your own delivered receipts.",
            "Classify the goal plan as tier 1 (fact), 2 (relationship), or 3 (causal). "
            "For tier 3 declare causal_scope and distinguish possibility, actual contribution, "
            "primary cause, sole cause, and repair sufficiency. Give each premise a concrete "
            "statement and conclusion_scope. Preserve identity fields when revising a judgment.",
            "Record missing evidence as UNRESOLVED, including necessary facts, structural "
            "relationships, mechanism conditions and the mechanism witness. A witness must "
            "explain evidence of the mechanism actually operating on the target at the relevant "
            "time. Conditions or Skill knowledge do not establish that it occurred.",
            "Keep global NECESSARY premises separate from SUFFICIENT_BRANCH members. Use the same "
            "alternative_group for members of one branch, and only earlier premise IDs for "
            "requires_premise_refs. Preserve premises with conflicting evidence.",
            "Classify material rivals as DEFEATER, ALTERNATIVE or CO_CONTRIBUTOR relative to the "
            "goal. Record their disposition and evidence or explain why they remain unresolved. "
            "Coexisting causes are compatible with a local actual contribution.",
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
            "or command permissions.",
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
