"""Bind authorised domain operations to the Case runtime."""

from functools import partial

from anthill.case.ledger import LedgerCapability, LedgerTool, UpdateLedger
from anthill.case.tools import DiagnosisCapability, SaveDiagnosisTool
from anthill.context.tools import RecallContext, recall
from anthill.context.topology import topology_snapshot
from anthill.contracts.errors import PermissionDenied
from anthill.evidence.search import SearchAccess, SearchObservationsTool
from anthill.evidence.sources import material as resolve_material
from anthill.evidence.tools import (
    EvidenceAccess, ObservationReadCapability, ReadObservationTool,
    WorkspaceEvidenceTool, RecordEvidenceTool, ReadEvidenceTool, SearchEvidenceTool,
)
from anthill.host import policy
from anthill.host.logical_updates import UpdateLogicalTopologyTool
from anthill.host.budget import BudgetResource, charge
from anthill.host.topology_collection import TopologyCollector
from anthill.host.topology_view import TopologyView, sync_topology_ledger
from anthill.topology.trace import TraceFeedback
from anthill.host.coverage import orphan_devices
from anthill.host.finish import FinishDiagnosisTool
from anthill.host.inference import current_attempt
from anthill.host.report_authority import admit_report
from anthill.host.time_budget import now as time, time_view
from anthill.case.results import propose_result
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY, SkillService
from anthill.knowledge.tools import LoadSkillTool
from anthill.tools import ToolContext
from anthill.tools.context import ObservationVisibility
from anthill.tools.registry import (
    ToolRegistry,
    register_feedback_tool,
    register_tool as _tool,
)
from anthill.network.tools import (
    ReadCliCapability,
    ReadCliTool,
    ListCommands,
    commands,
)
from anthill.network.tools import catalog as command_catalog_for
from anthill.reasoning.investigation import associate_read
from anthill.reasoning.tools import HypothesisCapability, RetractRelationTool, UpdateClaimTool, UpdateHypothesisTool
from anthill.topology.query import QueryTopologyTool
from anthill.topology.tools import (
    CorrectTopologyTool, RecordTopologyTool, query_structure, update_topology,
)


def runtime_hooks(
    *, roles, read_gateway, allow_model_raw_output=False,
    skill_registry=None, store=None, read_seconds=None, command_catalog=None, check_output=None,
    decision_source=None, topology_mode="disabled", workspace=None, options=None, native=False,
):
    """Bind one Case's frozen policy and real read gateway; SQLite owns all mutable state."""
    registered = frozenset(roles.ids())
    skills = skill_registry or DEFAULT_SKILL_REGISTRY

    snapshot = partial(topology_snapshot, allow_model_raw_output=allow_model_raw_output)
    material = partial(resolve_material, allow_model_raw_output=allow_model_raw_output)
    resolve = partial(policy.resolve, snapshot=snapshot, material=material)
    read_access = partial(policy.read_access, read_gateway=read_gateway, command_catalog=command_catalog)
    authorize = partial(
        policy.authorize, read_access=read_access, registered=registered,
        allow_model_raw_output=allow_model_raw_output, store=store, command_catalog=command_catalog,
        read_gateway=read_gateway, material=material, resolve=resolve,
    )
    catalog = partial(command_catalog_for, read_gateway=read_gateway)

    logical_enabled = bool(
        topology_mode != "disabled" and allow_model_raw_output and store is not None
        and (command_catalog or native)
    )
    view = TopologyView()
    files = None
    if native and logical_enabled and workspace:
        from anthill.host.topology_files import TopologyFiles

        files = TopologyFiles(workspace, view)
    authorize = partial(authorize, logical_updates=files is not None)
    collect = (TopologyCollector(store, read_gateway, read_seconds)
               if logical_enabled and topology_mode == "adaptive" else None)

    recall_tools = []
    project = None
    if not native:
        from anthill.context.history import history_hooks
        from anthill.context.projection import project_context

        project_history, recalled_message, interaction = history_hooks(
            authorize=authorize, resolve=resolve, material=material, catalog=catalog,
            allow_text=allow_model_raw_output, decision_source=decision_source,
        )
        project = partial(
            project_context, snapshot=snapshot, project_history=project_history, authorize=authorize,
            material=material, skills=skills, roles=roles,
            decision_source=decision_source,
            logical_select=view.select if logical_enabled else None,
        )

        recall_tools.append(_tool("recall_context", RecallContext, partial(
            recall, snapshot=snapshot, recalled_message=recalled_message,
            interaction=interaction,
        ), foldable=True))

    def observation_context(tx, case_id, actor):
        visible = ObservationVisibility(tx, case_id, actor)
        return ToolContext(
            case_id=case_id, agent_id=actor, role=tx.instances(case_id)[actor]["capability"],
            cli=ReadCliCapability(tx, case_id, actor, read_gateway=read_gateway,
                read_access=read_access, read_seconds=read_seconds, associate=associate_read,
                store=store, material=material, allow_model_raw_output=allow_model_raw_output,
                visible=visible, coordinator=collect.reads if collect else None),
            evidence=EvidenceAccess(tx, case_id, actor, visible=visible,
                                    enabled=allow_model_raw_output and store is not None),
            observation=ObservationReadCapability(tx, case_id, actor, store=store,
                allow_text=allow_model_raw_output, visible=visible),
            search=SearchAccess(tx, case_id, actor, store=store, allow_text=allow_model_raw_output,
                visible=visible),
        )

    def hypothesis_context(tx, case_id, actor):
        return HypothesisCapability(tx, case_id, actor, snapshot, material)

    topology = partial(update_topology, allow_model_raw_output=allow_model_raw_output)

    def diagnosis_context(tx, case_id, actor):
        return DiagnosisCapability(tx, case_id, actor, snapshot, check_output, propose_result)

    def ledger_context(tx, case_id, actor):
        return ToolContext(
            case_id=case_id,
            agent_id=actor,
            role=tx.instances(case_id)[actor]["capability"],
            ledger=LedgerCapability(
                tx, case_id, actor, snapshot=snapshot, material=material,
                allow_text=allow_model_raw_output,
            ),
        )

    def skill_context(tx, case_id, actor):
        return ToolContext(
            case_id=case_id,
            agent_id=actor,
            role=tx.instances(case_id)[actor]["capability"],
            skills=SkillService.for_case(
                tx, case_id, actor, registry=skills, read_gateway=read_gateway,
            ),
        )

    class QueryProvider:
        def __init__(self, tx, case_id, actor):
            self.tx, self.case_id, self.actor = tx, case_id, actor

        def logical(self, request):
            tx, case_id = self.tx, self.case_id
            if not logical_enabled:
                return TraceFeedback(status="FAILED", message="当前任务无逻辑快照访问权限，请查物理拓扑。")
            charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
            selection = view.select(tx, case_id)
            problem = None
            if request.vrf != "default" and request.vrf not in selection.vrfs:
                problem = "未找到该路由域，请核对 VPN 实例名及已采集的配置或路由表。"
            elif not selection.outputs:
                problem = "暂无完整静态回显，请核对设备和采集状态。"
            else:
                try:
                    page = selection.page(request)
                except ValueError:
                    problem = "当前回显冲突或无法解析，请回查原始观测。"
            if problem:
                page = dict(rows=[], snapshot=selection.version, scope=problem, truncated=False)
            if files and hasattr(request, "layer"):
                files.extend_page(tx, request, page)
            if problem and not page.get("agent_relations"):
                return TraceFeedback(status="FAILED", message=problem)
            return TraceFeedback(status="CANDIDATES", derived=page), {
                "logical_version": selection.version,
                "logical_request": tx.active_request(case_id, self.actor),
                "logical_parameters": request.model_dump(
                    include={"vlan", "address", "source", "destination", "vrf"}, exclude_none=True,
                ),
            }

        def query(self, query):
            return query_structure(self.tx, self.case_id, self.actor, query, snapshot=snapshot)

        def update(self, action, feedback_factory):
            return topology(self.tx, self.case_id, self.actor, action,
                            feedback_factory=feedback_factory)

    def query_context(tx, case_id, actor):
        return ToolContext(case_id=case_id, agent_id=actor,
                           role=tx.instances(case_id)[actor]["capability"],
                           topology=QueryProvider(tx, case_id, actor))

    tools = ToolRegistry([
        register_feedback_tool(WorkspaceEvidenceTool(workspace) if workspace else RecordEvidenceTool(),
                               observation_context),
        register_feedback_tool(ReadEvidenceTool(), observation_context),
        register_feedback_tool(SearchEvidenceTool(), observation_context),
        _tool("list_commands", ListCommands, partial(commands, catalog=catalog), foldable=True),
        register_feedback_tool(QueryTopologyTool(), query_context),
        register_feedback_tool(LedgerTool(), ledger_context),
        register_feedback_tool(UpdateLogicalTopologyTool(files),
                               lambda tx, case_id, actor: (tx, case_id, actor)),
        register_feedback_tool(FinishDiagnosisTool(), lambda tx, case_id, actor: None),
        register_feedback_tool(UpdateHypothesisTool(), hypothesis_context),
        register_feedback_tool(UpdateClaimTool(), hypothesis_context),
        register_feedback_tool(RetractRelationTool(), hypothesis_context),
        register_feedback_tool(SaveDiagnosisTool(), diagnosis_context),
        register_feedback_tool(RecordTopologyTool(), query_context),
        register_feedback_tool(CorrectTopologyTool(), query_context),
        register_feedback_tool(LoadSkillTool(), skill_context),
        *recall_tools,
        register_feedback_tool(SearchObservationsTool(), observation_context),
        register_feedback_tool(ReadObservationTool(), observation_context),
        register_feedback_tool(ReadCliTool(), observation_context, external=True),
    ])
    if workspace and options["bash_enabled"]:
        from anthill.host.bash import BashTool
        tools.register(*register_feedback_tool(
            BashTool(store, workspace, options["bash_timeout_seconds"] * 1000),
            lambda tx, case_id, actor: actor, external=True,
        ))
    hooks = {
        "validate_report": partial(admit_report, snapshot=snapshot),
        "tools": tools, "authorize": authorize, "resolve": resolve,
        "project": project,
        "collect": collect,
        "sync_ledger": (partial(sync_topology_ledger, view=view, adaptive=collect is not None)
                        if logical_enabled else None),
    }
    if native and allow_model_raw_output and workspace:
        from anthill.host.bash_receipts import bash_windows
        from anthill.host.knowledge_files import KnowledgeFiles

        hooks["knowledge_files"] = KnowledgeFiles(workspace)
        hooks["bash_windows"] = partial(bash_windows, workspace)
        if logical_enabled:
            hooks["topology_files"] = files
            hooks["capture_topology"] = workspace.capture_topology
            hooks["expand_topology"] = view.expand
            hooks["workspace"] = workspace
    return hooks


def validate_runtime_input(store, case_id, context, resolve, authorize, *, project=None):
    """Check the exact transport projection again; do not add newly arrived events to it."""
    actor = context["instance_handle"]
    error = None
    # Revalidation can verify archive captures, which reserves and charges scan bytes.
    # Commit those charges even if a later validation check rejects the input.
    with store.transaction() as tx:
        try:
            owner, limits = tx.execution(case_id)
            rows = tx.instances(case_id)
            attempt = current_attempt.get()
            if attempt and (rows.get(actor, {}).get("turn") != attempt.turn
                            or attempt.reservation not in tx.budget(case_id)[1].reservations):
                raise PermissionDenied("MODEL_INPUT_INACTIVE")
            if (actor not in rows or rows[actor]["status"] != "RUNNING" or rows[owner]["status"] == "DONE"
                    or context["capability"] != rows[actor]["capability"]
                    or time() >= limits["deadline"]
                    or not authorize(tx, case_id, actor, "invoke", rows[actor]["capability"])):
                raise PermissionDenied("MODEL_INPUT_INACTIVE")
            if project and orphan_devices(tx, case_id, rows[actor]["task_id"]):
                raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
            from anthill.context.projection import validate_projection
            validate_projection(tx, case_id, actor, owner, context, resolve, authorize, project)
            if limits.get("finalization_reserve_seconds"):
                expected = time_view(limits, time())
                if not expected["remaining_seconds"]:
                    raise PermissionDenied("MODEL_INPUT_INACTIVE")
                view = context.get("time_budget", {})
                if any(view.get(k) != expected[k] for k in ("phase", "finalization_reserve_seconds")):
                    raise PermissionDenied("MODEL_INPUT_STALE")
        except Exception as exc:
            error = exc
    if error is not None:
        raise error
