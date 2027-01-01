"""Case-wide read-only topology files. Only domain tools grant evidence and pins."""

import json

from anthill.host.exceptions import BudgetExceeded
from anthill.host.functional_markdown import functional_markdown
from anthill.host.logical_updates import annotate, contributions, supplement
from anthill.host.physical import handoff_overview, restore_physical
from anthill.host.policy import authorized_stdout
from anthill.host.shared_files import SharedFiles, observation_paths
from anthill.topology.derived import format_logical_refs
from anthill.topology.expansion.layer2 import vlan_hints
from anthill.topology.expansion.protocols import interface_scopes, scoped_vrrp_groups
from anthill.topology.flow import symptom_vlans
from anthill.topology.pool import content
from anthill.topology.query import QueryTopologyInput, source_lookup
from anthill.topology.versions import topology_version


def _rows(snapshot, layer, **filters):
    query = QueryTopologyInput(layer=layer, purpose="Workspace", **filters)
    return format_logical_refs(list(snapshot.rows(query)))


def _l2(snapshot, symptom):
    vlans = set(symptom_vlans(symptom))
    mentions = []
    for first, last, ref in vlan_hints(snapshot.outputs):
        if first == last:
            vlans.add(first)
        mentions.append(dict(first=first, last=last, refs=[ref]))
    links = [dict(ports=[link.left, link.right], refs=[link.ref]) for link in snapshot.links]
    graphs = {}
    for vlan in sorted(vlans):
        try:
            graphs[str(vlan)] = _rows(snapshot, "l2", vlan=vlan)
        except ValueError:
            graphs[str(vlan)] = dict(status="unresolved")
    return dict(
        lldp=format_logical_refs(links),
        mentions=format_logical_refs(mentions),
        vlans=graphs,
        scope="Explicit and symptom VLANs. Ranges do not imply active VLANs.",
    )


def _routing_domain(snapshot, vrf):
    paths = snapshot.paths_for(vrf)
    routes = [
        dict(
            device=device,
            prefix=str(row.prefix),
            protocol=row.protocol,
            via=str(row.via) if row.via else None,
            interface=row.interface,
            refs=row.refs,
        )
        for device, row in paths.installed_routes()
    ]
    return dict(
        vrf=vrf,
        addresses=format_logical_refs(list(paths.address_bindings())),
        routes=format_logical_refs(routes),
        gaps=paths.gaps,
    )


def _l3(snapshot):
    scope = interface_scopes(snapshot.outputs)
    vips = {
        vip
        for output in snapshot.outputs
        if output.command == "display vrrp verbose"
        for _, _, vip, _, _, _, vrf in scoped_vrrp_groups(output, scope)
        if vrf == "default"
    }
    lookups = {}
    for vip in sorted(vips):
        try:
            lookups[vip] = _rows(snapshot, "l3", address=vip)
        except ValueError:
            lookups[vip] = dict(status="unresolved")
    return dict(
        **_routing_domain(snapshot, "default"),
        vrrp_lookups=lookups,
        vrfs={vrf: _routing_domain(snapshot, vrf) for vrf in snapshot.vrfs},
        scope="Candidate owners and routes. Query other destinations with dst_ip.",
    )


def _logical(snapshot, symptom):
    meta = dict(
        snapshot=snapshot.version,
        captures=len(snapshot.outputs),
        excluded=snapshot.gaps,
        conflicts=snapshot.conflicts,
    )
    for layer in ("l2", "l3", "functional"):
        try:
            if layer == "l2":
                data = _l2(snapshot, symptom)
            elif layer == "l3":
                data = _l3(snapshot)
            else:
                data = dict(rows=_rows(snapshot, layer))
        except ValueError:
            data = dict(status="unresolved")
        yield layer, {**meta, **data}


def _index(tx, case, workspace):
    paths = observation_paths(workspace)
    entries = {}
    for row in tx.observations(case.case_id):
        if not authorized_stdout(case, row):
            continue
        raw = next(r for r in row.outputs if r.stream == "stdout")
        path = paths(row, raw.digest)
        entries[row.observation_id] = dict(
            device=row.device,
            command=row.command,
            path=path,
            lines=raw.total_lines,
            sha256=raw.digest,
            collected_at=row.collected_at.isoformat(),
        )
    return dict(snapshot_id=workspace.version, observations=entries)


def topology_json(data):
    """Keep each topology record and its references on one grep-friendly line."""
    compact = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode

    def render(value):
        if isinstance(value, list) and value:
            return "[\n" + ",\n".join(map(compact, value)) + "\n]"
        if isinstance(value, dict) and any(isinstance(v, (dict, list)) for v in value.values()):
            fields = (compact(key) + ":" + render(item) for key, item in value.items())
            return "{\n" + ",\n".join(fields) + "\n}"
        return compact(value)

    return render(data).encode()


class TopologyFiles:
    """Publish between serialized DSH actions. Ledger files stay in private mounts."""

    def __init__(self, workspace, view):
        self.workspace = workspace
        self.view = view
        self.files = SharedFiles(workspace.base / "topology")
        self.snapshot = None
        self.analyzer_ids = {}
        self.revision = 0
        self.layers = {}

    def extend_page(self, tx, query, page):
        scope = query.vlan or query.address
        if query.vrf != "default":
            scope = (query.vrf, scope)
        ids = annotate(page["rows"], query.layer, scope)
        self.analyzer_ids.update(ids)
        active, revision = contributions(tx, self.workspace.case_id)
        page.update(
            supplement(active, query.layer, ids, page["snapshot"], query), revision=revision
        )

    def _write(self, name, data):
        self.files.publish(f"{name}.json", topology_json(data))
        if name == "functional":
            self.files.publish("functional.md", functional_markdown(data).encode())

    def attach(self, tx, actor):
        self.refresh(tx)
        self.files.attach(self.workspace.agent(actor).topology)

    def initial_scope(self, tx):
        case = self.workspace.case_id
        leads = None
        if self.workspace.static:
            try:
                leads = restore_physical(tx, case, self.view.select(tx, case))
            except BudgetExceeded:
                pass
        overview, pins = handoff_overview(tx, case)
        if leads:
            overview["unconfirmed_lldp"] = leads
        return overview, pins

    def ledger_hints(self, mentions, targets):
        """Use only the current published layers. Adjacency is a lead, not a path."""
        if self.snapshot is None:
            return set(), set()
        owners = {
            row["device"].upper() for row in self.layers["l3"].get("addresses", ())
            if row["address"] in mentions
        }
        focus = mentions | targets | owners
        neighbors = set()
        for link in self.layers["l2"].get("lldp", ()):
            devices = {device.upper() for device, _ in link["ports"]}
            if devices & focus:
                neighbors.update(devices)
        return owners, neighbors

    def refresh_index(self, tx):
        case = tx.get(self.workspace.case_id)
        self.workspace.sync(tx)
        self._write("observation_index", _index(tx, case, self.workspace))

    def refresh(self, tx):
        self.refresh_index(tx)
        case = tx.get(self.workspace.case_id)
        _, visible = source_lookup(tx, case, True)
        pool = visible(tx.topology(case.case_id))
        physical = dict(
            nodes=[content(n) for n in pool.nodes.values()],
            edges=[content(e) for e in pool.edges.values()],
        )
        self._write("physical", dict(snapshot=topology_version(pool.citation_basis()), **physical))
        try:
            snapshot = self.view.select(tx, case.case_id)
        except BudgetExceeded:
            for layer in ("l2", "l3", "functional"):
                self._write(layer, dict(status="unavailable", reason="ARCHIVE_SCAN_BUDGET"))
            self.snapshot = None
            self.analyzer_ids.clear()
            return
        active, revision = contributions(tx, case.case_id)
        if snapshot is self.snapshot and revision == self.revision:
            return
        if snapshot is not self.snapshot:
            self.analyzer_ids.clear()
            symptom = " ".join(s.description for s in case.task.goal.symptoms)
            self.layers = dict(_logical(snapshot, symptom))
            for name, data in self.layers.items():
                for key in ("rows", "lldp", "mentions", "routes", "addresses"):
                    self.analyzer_ids.update(annotate(data.get(key, []), name))
                for vrf, domain in data.get("vrfs", {}).items():
                    for key in ("routes", "addresses"):
                        self.analyzer_ids.update(annotate(domain[key], name, vrf))
                for key in ("vlans", "vrrp_lookups"):
                    for scope, rows in data.get(key, {}).items():
                        if isinstance(rows, list):
                            param = int(scope) if key == "vlans" else scope
                            self.analyzer_ids.update(annotate(rows, name, param))
        for name, data in self.layers.items():
            ids = {k for k, layer in self.analyzer_ids.items() if layer == name}
            additions = supplement(active, name, ids, snapshot.version)
            self._write(name, dict(data, **additions, revision=revision))
        self.snapshot = snapshot
        self.revision = revision
