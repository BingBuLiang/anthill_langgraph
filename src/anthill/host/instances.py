"""Short-lived views of committed agent identities. SQLite owns mutable state."""

from dataclasses import dataclass

from anthill.agents.models import AgentBlueprint
from anthill.case.records import CaseStatus
from anthill.contracts.errors import ContractViolation
from anthill.host.history import GENERAL

ROOT_TASK = "T0"


def root_task_actor(tx, case_id):
    """Find a replay principal even before Scoping hands off to a notified GDA."""
    owner, _ = tx.execution(case_id)
    rows = tx.instances(case_id)
    if rows.get(owner, {}).get("task_id"):
        return owner
    return next(
        (key for key, row in rows.items()
         if row["task_id"] == ROOT_TASK and row["capability"] == GENERAL),
        None,
    )


@dataclass(frozen=True, slots=True)
class Workspace:
    case_id: str
    agent_id: str

    def history(self, tx):
        return tx.history(self.case_id, self.agent_id)

    def pending(self, tx):
        return tx.pending(self.case_id, self.agent_id)


@dataclass(frozen=True, slots=True)
class Agent:
    blueprint: AgentBlueprint
    workspace: Workspace
    task_id: str | None
    hypothesis_id: str | None

    @property
    def agent_id(self):
        return self.workspace.agent_id

    @classmethod
    def load(cls, case_id, row, roles):
        if row["case_id"] != case_id:
            raise ContractViolation("INSTANCE_CASE_MISMATCH")
        role = row["capability"]
        if (
            role not in roles.ids()
            or row["fingerprint"] != roles.get(role).configuration_fingerprint
        ):
            raise ContractViolation("RECOVERY_ROLE_CHANGED")
        return cls(
            roles.get(role),
            Workspace(case_id, row["agent_id"]),
            row["task_id"],
            row["hypothesis_id"],
        )


def create_agent(tx, case_id, blueprint, *, task_id=None, hypothesis_id=None):
    if tx.get(case_id).status not in {CaseStatus.CREATED, CaseStatus.RUNNING}:
        raise ContractViolation("CASE_NOT_OPEN")
    agent_id = tx.add_instance(
        case_id,
        blueprint.definition_id,
        fingerprint=blueprint.configuration_fingerprint,
        task_id=task_id,
        hypothesis_id=hypothesis_id,
    )
    if tx.execution(case_id)[0]:
        tx.record(
            case_id,
            kind="agent_created",
            actor=agent_id,
            role=blueprint.definition_id,
            task_id=task_id,
            hypothesis_id=hypothesis_id,
            fingerprint=blueprint.configuration_fingerprint,
        )
    return Agent(blueprint, Workspace(case_id, agent_id), task_id, hypothesis_id)
