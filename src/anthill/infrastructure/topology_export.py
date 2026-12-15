"""Read-only operator export of the committed Case Topology Pool."""

from pathlib import Path

from anthill.contracts.errors import ContractViolation
from anthill.infrastructure.export_files import export_target, serialize, write_atomic
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def export_topology(db_path: Path, case_id: str, directory: Path) -> Path:
    """Export only the structured pool, not raw evidence, prompts or run archives."""
    store = SQLiteDomainStore(db_path, read_only=True)
    with store.transaction(write=False) as tx:
        try:
            pool = tx.topology(case_id)
        except KeyError as exc:
            raise ContractViolation("TOPOLOGY_EXPORT_CASE_NOT_FOUND") from exc
    topology_json = serialize(pool.model_dump(mode="json"))
    directory.mkdir(parents=True, exist_ok=True)
    json_path = export_target(directory, "topology_pool.json", db_path)
    write_atomic(json_path, topology_json)
    return json_path
