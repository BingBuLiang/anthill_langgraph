"""Provision a GNS3 project skeleton from a lab.json produced by ctbench_to_lab.py.

Standalone usage (no packages required):
python provision_gns3.py --lab lab.json --dotenv .env --project my-network
Set GNS3_HOST, GNS3_USERNAME, GNS3_PASSWORD and optionally GNS3_PORT in
the environment or in a UTF-8 file with one KEY=value per line.

This is a write-path provisioning tool, kept separate from the read-only
``anthill.gns3`` diagnosis adapter. It only creates a brand-new project and
never touches existing projects. Default mode is a dry run; pass ``--apply``
to send POST/PUT requests. Nodes stay stopped by design (the skeleton uses
built-in placeholders only: Linux hosts use the built-in VPCS template and
network devices use the built-in Ethernet switch template with original
interface names mapped onto switch ports, so real images can be attached
later).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

_PORT_SUFFIX = re.compile(r"\([^)]*\)\s*$")
_PORT_ALIASES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^hundredgig(?:abit)?e(?:thernet)?|^hge(?=\d)"), "hge"),
    (re.compile(r"^gigabitethernet|^ge(?=\d)|^gi(?=\d)"), "ge"),
    (re.compile(r"^ethernet|^eth(?=\d)"), "eth"),
    (re.compile(r"^eth-?trunk|^port-?channel|^po(?=\d)"), "po"),
)
HOST_PLACEHOLDER = "VPCS"
NETWORK_PLACEHOLDER = "Ethernet switch"


def load_dotenv(path: Path) -> dict[str, str | None]:
    if not path.is_file():
        return dict(os.environ)
    try:
        from dotenv import dotenv_values
    except ImportError:
        # Standalone copies support simple assignments without python-dotenv.
        values: dict[str, str | None] = {}
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.partition("=")
            key = key.strip()
            if not sep or not key or key.startswith("#"):
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
                value = value[1:-1]
            values[key] = value
    else:
        values = dict(dotenv_values(path, encoding="utf-8-sig"))
    return {**values, **os.environ}


def canon_port(port: str) -> str:
    value = _PORT_SUFFIX.sub("", port.strip()).lower().replace(" ", "")
    for pattern, replacement in _PORT_ALIASES:
        match = pattern.match(value)
        if match:
            return replacement + value[match.end():]
    return value


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Gns3ProvisionClient:
    """Minimal token-authenticated client for the provisioning endpoints only."""

    def __init__(
        self, endpoint: str, *, username: str, password: str, timeout: float = 20.0,
    ) -> None:
        if not username or not password:
            raise ValueError("GNS3_USERNAME and GNS3_PASSWORD are required.")
        self.endpoint = endpoint.rstrip("/")
        self.timeout = timeout
        self._username = username
        self._password = password
        self._token: str | None = None
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect(),
        )

    def _request(self, method: str, path: str, body: dict | None = None,
                 token: str | None = None) -> tuple[int, Any]:
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = "Bearer " + token
        request = urllib.request.Request(
            self.endpoint + path, data=data, headers=headers, method=method,
        )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:400].decode("utf-8", "replace")
            raise ValueError(f"GNS3 {method} {path} failed: HTTP {exc.code} {detail}") from None
        except urllib.error.URLError as exc:
            raise ValueError(f"GNS3 {method} {path} failed: {exc.reason}") from None

    def authenticate(self) -> None:
        if self._token is None:
            status, payload = self._request(
                "POST", "/v3/access/users/authenticate",
                {"username": self._username, "password": self._password},
            )
            token = payload.get("access_token") if isinstance(payload, dict) else None
            if status != 200 or not isinstance(token, str) or not token:
                raise ValueError("GNS3 authentication failed.")
            self._token = token

    def get(self, path: str) -> Any:
        self.authenticate()
        status, payload = self._request("GET", path, token=self._token)
        if status == 401:
            self._token = None
            self.authenticate()
            status, payload = self._request("GET", path, token=self._token)
        if not 200 <= status < 300:
            raise ValueError(f"GNS3 GET {path} failed: HTTP {status}")
        return payload

    def write(self, method: str, path: str, body: dict) -> Any:
        self.authenticate()
        status, payload = self._request(method, path, body, token=self._token)
        if not 200 <= status < 300:
            raise ValueError(f"GNS3 {method} {path} failed: HTTP {status}")
        return payload


def build_provision_client(config: dict[str, str | None]) -> Gns3ProvisionClient:
    host = (config.get("GNS3_HOST") or "").strip()
    port = (config.get("GNS3_PORT") or "").strip() or "3080"
    if not host:
        raise ValueError("GNS3_HOST is required.")
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError("GNS3_PORT must be a TCP port number.")
    timeout = (config.get("ANTHILL_GNS3_HTTP_TIMEOUT") or "20").strip() or "20"
    return Gns3ProvisionClient(
        f"http://{host}:{int(port)}",
        username=config.get("GNS3_USERNAME") or "",
        password=config.get("GNS3_PASSWORD") or "",
        timeout=float(timeout),
    )


def _placeholder(node: dict[str, Any]) -> str:
    return HOST_PLACEHOLDER if node.get("kind") == "host" else NETWORK_PLACEHOLDER


def _positions(nodes: list[dict[str, Any]]) -> dict[str, tuple[int, int]]:
    ordered = sorted(nodes, key=lambda item: str(item["name"]))
    columns = 4 if len(ordered) > 6 else 3
    return {
        str(node["name"]): (40 + (index % columns) * 240, 40 + (index // columns) * 180)
        for index, node in enumerate(ordered)
    }


def _used_ports(lab: dict[str, Any]) -> dict[str, list[str]]:
    used: dict[str, list[str]] = {}
    for link in lab["links"]:
        for side in ("a", "b"):
            endpoint = link[side]
            ports = used.setdefault(endpoint["device"], [])
            if endpoint["port"] not in ports:
                ports.append(endpoint["port"])
    return used


def check_project_name(client: Gns3ProvisionClient, project: str) -> list[str]:
    existing = client.get("/v3/projects")
    if not isinstance(existing, list):
        raise ValueError("Invalid GNS3 project listing.")
    names = [str(item.get("name")) for item in existing if isinstance(item, dict)]
    if project in names:
        raise ValueError(
            f"GNS3 project {project!r} already exists; choose another --project name."
        )
    return names


def build_plan(lab: dict[str, Any], project: str) -> dict[str, Any]:
    nodes = lab.get("nodes") or []
    links = lab.get("links") or []
    if not nodes:
        raise ValueError("lab.json has no nodes.")
    positions = _positions(nodes)
    return {
        "project": project,
        "mode": "dry-run",
        "nodes": [
            {
                "name": node["name"],
                "platform": node.get("platform"),
                "kind": node.get("kind"),
                "placeholder_template": _placeholder(node),
                "position": {"x": positions[node["name"]][0], "y": positions[node["name"]][1]},
            }
            for node in sorted(nodes, key=lambda item: str(item["name"]))
        ],
        "links": [
            {
                "a": f"{link['a']['device']}:{link['a']['port']}",
                "b": f"{link['b']['device']}:{link['b']['port']}",
                "evidence": link.get("evidence", []),
            }
            for link in links
        ],
        "used_ports": {dev: ports for dev, ports in sorted(_used_ports(lab).items())},
    }


def _resolve_endpoint(
    node: dict[str, Any], port: str, used_index: int | None = None,
) -> tuple[int, int]:
    ports = node.get("ports") or []
    lookup: dict[str, tuple[int, int]] = {}
    for entry in ports:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        adapter = entry.get("adapter_number")
        number = entry.get("port_number")
        if isinstance(name, str) and type(adapter) is int and type(number) is int:
            lookup.setdefault(canon_port(name), (adapter, number))
    key = canon_port(port)
    if key in lookup:
        return lookup[key]
    if node.get("node_type") == "vpcs" and ports:
        entry = ports[0]
        return int(entry.get("adapter_number", 0)), int(entry.get("port_number", 0))
    if used_index is not None and 0 <= used_index < len(ports):
        entry = ports[used_index]
        return int(entry.get("adapter_number", 0)), int(entry.get("port_number", 0))
    raise ValueError(f"No GNS3 port for {node.get('name')} {port!r}")


def create_project(
    client: Gns3ProvisionClient, project: str, lab: dict[str, Any],
) -> dict[str, Any]:
    """Create a fixed project with placeholder nodes and links; return its node records."""
    check_project_name(client, project)
    nodes = lab.get("nodes") or []
    if not nodes:
        raise ValueError("lab.json has no nodes.")
    positions = _positions(nodes)
    used = _used_ports(lab)
    created = client.write("POST", "/v3/projects", {"name": project})
    project_id = created.get("project_id") if isinstance(created, dict) else None
    if not isinstance(project_id, str) or not project_id:
        raise ValueError("GNS3 did not return a project_id.")

    created_nodes: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    for node_info in sorted(nodes, key=lambda item: str(item["name"])):
        name = str(node_info["name"])
        is_host = _placeholder(node_info) == HOST_PLACEHOLDER
        x, y = positions[name]
        body: dict[str, Any] = {
            "compute_id": "local",
            "name": name,
            "node_type": "vpcs" if is_host else "ethernet_switch",
            "x": x,
            "y": y,
        }
        if not is_host:
            ordered_ports = used.get(name, [])
            if ordered_ports:
                body["properties"] = {
                    "ports_mapping": [
                        {"name": port, "port_number": index, "type": "access", "vlan": 1}
                        for index, port in enumerate(ordered_ports)
                    ],
                }
        node = client.write("POST", f"/v3/projects/{project_id}/nodes", body)
        if not isinstance(node, dict) or not isinstance(node.get("node_id"), str):
            raise ValueError(f"GNS3 did not return a node for {name}.")
        if node.get("name") != name:
            node = client.write(
                "PUT", f"/v3/projects/{project_id}/nodes/{node['node_id']}", {"name": name},
            )
        if not node.get("ports"):
            node = client.get(f"/v3/projects/{project_id}/nodes/{node['node_id']}")
        created_nodes[name] = node
        if not is_host and used.get(name):
            actual = {canon_port(str(p.get("name", ""))) for p in node.get("ports") or []
                      if isinstance(p, dict)}
            requested = {canon_port(port) for port in used[name]}
            if not requested <= actual:
                warnings.append(
                    f"{name}: some interface names not mapped by GNS3 switch placeholder"
                )

    created_links = 0
    for link in lab.get("links") or []:
        endpoint_refs = []
        for side in ("a", "b"):
            endpoint = link[side]
            name = endpoint["device"]
            node = created_nodes[name]
            used_index = used.get(name, []).index(endpoint["port"])
            adapter, number = _resolve_endpoint(node, endpoint["port"], used_index)
            endpoint_refs.append({
                "node_id": node["node_id"],
                "adapter_number": adapter,
                "port_number": number,
            })
        client.write("POST", f"/v3/projects/{project_id}/links", {"nodes": endpoint_refs})
        created_links += 1

    return {
        "project": project,
        "project_id": project_id,
        "nodes": created_nodes,
        "created_links": created_links,
        "warnings": warnings,
    }


def apply_lab(args: argparse.Namespace, lab: dict[str, Any]) -> int:
    config = load_dotenv(args.dotenv)
    client = build_provision_client(config)
    plan = build_plan(lab, args.project)
    existing_names = check_project_name(client, args.project)
    if not args.apply:
        plan["mode"] = "dry-run"
        plan["existing_projects"] = existing_names
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        print("dry-run only; pass --apply to create the project.", file=sys.stderr)
        return 0

    created = create_project(client, args.project, lab)
    project_id = created["project_id"]
    print(f"project_id={project_id}", flush=True)
    final_nodes = client.get(f"/v3/projects/{project_id}/nodes")
    final_links = client.get(f"/v3/projects/{project_id}/links")
    project = client.get(f"/v3/projects/{project_id}")
    summary = {
        "project": args.project,
        "project_id": project_id,
        "project_status": project.get("status") if isinstance(project, dict) else None,
        "nodes": len(final_nodes) if isinstance(final_nodes, list) else None,
        "links": len(final_links) if isinstance(final_links, list) else None,
        "created_links": created["created_links"],
        "started": sorted(
            str(item.get("name")) for item in final_nodes or []
            if isinstance(item, dict) and item.get("status") == "started"
        ),
        "warnings": created["warnings"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    directory = Path(__file__).resolve().parent
    root = directory.parent if directory.name == "scripts" else directory
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lab", type=Path, default=root / ".anthill/gns3/lab-q37-subset.json")
    parser.add_argument("--dotenv", type=Path, default=root / ".env")
    parser.add_argument("--project", default="ctbench-q37-skeleton")
    parser.add_argument("--apply", action="store_true", help="Create the project, nodes and links")
    args = parser.parse_args(argv)
    try:
        lab = json.loads(args.lab.read_text(encoding="utf-8-sig"))
        if not isinstance(lab, dict):
            raise ValueError("lab.json must contain a JSON object.")
        return apply_lab(args, lab)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"provision_gns3: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
