"""Read-only operator export of the committed Case Topology Pool."""

from pathlib import Path

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.contracts.errors import ContractViolation
from anthill.infrastructure.diagnosis_graph_svg import render_topology_svg
from anthill.infrastructure.export_files import serialize, write_atomic
from anthill.topology.visualization import topology_svg_view


def export_topology(db_path: Path, case_id: str, directory: Path) -> tuple[Path, Path]:
    """Export only the structured pool, not raw evidence, prompts or run archives."""
    store = SQLiteDomainStore(db_path, read_only=True)
    with store.transaction(write=False) as tx:
        try:
            pool = tx.topology(case_id)
        except KeyError as exc:
            raise ContractViolation("TOPOLOGY_EXPORT_CASE_NOT_FOUND") from exc
    topology_json = serialize(pool.model_dump(mode="json"))
    topology_svg = render_topology_svg(topology_svg_view(pool))
    directory.mkdir(parents=True, exist_ok=True)
    json_path, svg_path = (directory / f"topology_pool.{ext}" for ext in ("json", "svg"))
    if db_path.resolve() in {json_path.resolve(), svg_path.resolve()}:
        raise ContractViolation("TOPOLOGY_EXPORT_TARGET_IS_STATE_DB")
    write_atomic(json_path, topology_json)
    write_atomic(svg_path, topology_svg)
    return json_path, svg_path
