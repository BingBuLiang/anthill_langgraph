"""Compatibility for the v2 overview and offline YAML examples."""

from anthill.context.topology_projection import index as _index
from anthill.context.topology_projection import project_topology


def scoping_adjacency(overview, focus=None, *, source=None, question=""):
    """BFS orders presentation only. 'at' marks the stored endpoint, not traffic.

    Physical links and attachment hints determine display distance. Other
    relations are displayed but cannot shorten a physical neighborhood.
    """
    nodes = _index(overview["nodes"])
    edges = _index(overview["edges"])
    focus = focus or {}
    details = _index(focus.get("nodes", ()))
    links = _index(focus.get("edges", ()))
    for selected, visible in ((details, nodes), (links, edges)):
        for key, row in selected.items():
            if key not in visible or any(row.get(k) != v for k, v in visible[key].items()):
                raise ValueError("detail outside authorized overview or inconsistent snapshot")
            extra = {k: v for k, v in row.items() if k not in visible[key]}
            visible[key] = dict(visible[key], detail=extra)
    graph = dict(overview, nodes=list(nodes.values()), edges=list(edges.values()))
    return project_topology(graph, source=source, question=question, focus=details)


def render_yaml(view):
    """Optional text renderer for a model-message boundary or offline comparison."""
    import yaml

    class Dumper(yaml.SafeDumper):
        def ignore_aliases(self, data):
            return True

        def represent_dict(self, data):
            compact = isinstance(data, dict) and set(data) == {"peer", "edge", "at"}
            return self.represent_mapping("tag:yaml.org,2002:map", data, flow_style=compact)

    Dumper.add_representer(dict, Dumper.represent_dict)
    return yaml.dump(view, Dumper=Dumper, sort_keys=False, allow_unicode=True, width=120)
