"""Provision a GNS3 project from a lab JSON document.

Standalone usage (no packages required):
python provisson_gns3-test.py --lab lab.json --dotenv .env --project my-network
Set GNS3_HOST, GNS3_USERNAME, GNS3_PASSWORD and optionally GNS3_PORT in
the environment or in a UTF-8 file with one KEY=value per line.

The input document has two sections::

    {
      "nodes": [{
        "project_id": "...", "node_id": "...", "node_type": "docker",
        "image": "ce12800:latest", "adapter_numbers": 4, "x": 0, "y": 0
      }],
      "links": [{
        "link_id": "...",
        "nodes": [{
          "node_id": "...", "name": "...", "port_name": "eth0",
          "adapter_number": 0, "port_number": 0
        }]
      }]
    }

Each node is created from its ``node_type``:

* ``docker``: ``image`` and ``adapter_numbers`` are sent as
  ``properties.image`` and ``properties.adapters``.
* ``qemu``: ``image`` is sent as ``properties.hda_disk_image`` with
  ``properties.platform`` (optional node field ``platform``, default
  ``x86_64``), ``properties.hda_disk_interface`` (optional node field,
  default ``virtio``) and ``properties.adapters``.
* other node types: no extra properties are sent.

Input ``project_id``/``node_id``/``link_id`` values are
labels only: GNS3 assigns the real IDs, which the script maps back through the
input ``node_id`` references in links. Links are created with the explicit
``node_id`` + ``adapter_number`` + ``port_number`` endpoints.

This is a write-path provisioning tool, kept separate from the read-only
``anthill.gns3`` diagnosis adapter. It only creates a brand-new project (with
``--delete``, an existing project with the same name is removed first) and
never touches other projects. Default mode is a dry run; pass ``--apply``
to send POST/PUT/DELETE requests. Nodes stay stopped by design.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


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

    def write(self, method: str, path: str, body: dict | None = None) -> Any:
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


def _require_int(value: Any, field: str) -> int:
    if type(value) is not int:
        raise ValueError(f"{field} must be an integer.")
    return value


def _normalize_nodes(lab: dict[str, Any]) -> list[dict[str, Any]]:
    raw_nodes = lab.get("nodes") or []
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise ValueError("lab.json has no nodes.")
    nodes: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_nodes):
        if not isinstance(raw, dict):
            raise ValueError("lab.json nodes must be JSON objects.")
        node_id = raw.get("node_id")
        if not isinstance(node_id, str) or not node_id:
            raise ValueError(f"node[{index}] is missing node_id.")
        if node_id in seen:
            raise ValueError(f"duplicate node_id {node_id!r}.")
        seen.add(node_id)
        node_type = raw.get("node_type")
        if not isinstance(node_type, str) or not node_type:
            raise ValueError(f"node {node_id!r} is missing node_type.")
        name = raw.get("name") or node_id
        if not isinstance(name, str):
            raise ValueError(f"node {node_id!r} has an invalid name.")
        image = raw.get("image")
        if image is not None and (not isinstance(image, str) or not image):
            raise ValueError(f"node {node_id!r} has an invalid image.")
        adapters = raw.get("adapter_numbers")
        if adapters is not None and (type(adapters) is not int or adapters < 1):
            raise ValueError(f"node {node_id!r} adapter_numbers must be a positive integer.")
        x = raw.get("x", 40 + (index % 3) * 240)
        y = raw.get("y", 40 + (index // 3) * 180)
        platform = raw.get("platform")
        if platform is not None and (not isinstance(platform, str) or not platform):
            raise ValueError(f"node {node_id!r} has an invalid platform.")
        disk_interface = raw.get("hda_disk_interface")
        if disk_interface is not None and (
            not isinstance(disk_interface, str) or not disk_interface
        ):
            raise ValueError(f"node {node_id!r} has an invalid hda_disk_interface.")
        nodes.append({
            "node_id": node_id,
            "name": name,
            "node_type": node_type,
            "image": image,
            "adapter_numbers": adapters,
            "platform": platform,
            "hda_disk_interface": disk_interface,
            "x": _require_int(x, f"node {node_id!r} x"),
            "y": _require_int(y, f"node {node_id!r} y"),
        })
    return nodes


def _node_properties(node: dict[str, Any]) -> dict[str, Any]:
    node_type = node["node_type"]
    properties: dict[str, Any] = {}
    if node_type == "docker":
        if node["image"] is None:
            raise ValueError(f"node {node['node_id']!r} (docker) is missing image.")
        properties["image"] = node["image"]
        if node["adapter_numbers"] is not None:
            properties["adapters"] = node["adapter_numbers"]
    elif node_type == "qemu":
        if node["image"] is None:
            raise ValueError(f"node {node['node_id']!r} (qemu) is missing image.")
        properties["hda_disk_image"] = node["image"]
        properties["hda_disk_interface"] = node["hda_disk_interface"] or "virtio"
        properties["platform"] = node["platform"] or "x86_64"
        if node["adapter_numbers"] is not None:
            properties["adapters"] = node["adapter_numbers"]
    return properties


def _normalize_links(lab: dict[str, Any], node_ids: set[str]) -> list[dict[str, Any]]:
    raw_links = lab.get("links") or []
    if not isinstance(raw_links, list):
        raise ValueError("lab.json links must be a JSON array.")
    links: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_links):
        if not isinstance(raw, dict):
            raise ValueError("lab.json links must be JSON objects.")
        link_id = raw.get("link_id") or f"link-{index}"
        if not isinstance(link_id, str):
            raise ValueError(f"link[{index}] has an invalid link_id.")
        raw_endpoints = raw.get("nodes") or []
        if not isinstance(raw_endpoints, list) or len(raw_endpoints) < 2:
            raise ValueError(f"link {link_id!r} must have at least two endpoints.")
        endpoints: list[dict[str, Any]] = []
        for endpoint in raw_endpoints:
            if not isinstance(endpoint, dict):
                raise ValueError(f"link {link_id!r} endpoints must be JSON objects.")
            node_id = endpoint.get("node_id")
            if node_id not in node_ids:
                raise ValueError(f"link {link_id!r} references unknown node_id {node_id!r}.")
            endpoints.append({
                "node_id": node_id,
                "name": str(endpoint.get("name") or node_id),
                "port_name": endpoint.get("port_name"),
                "adapter_number": _require_int(
                    endpoint.get("adapter_number"), f"link {link_id!r} adapter_number",
                ),
                "port_number": _require_int(
                    endpoint.get("port_number"), f"link {link_id!r} port_number",
                ),
            })
        links.append({"link_id": link_id, "nodes": endpoints})
    return links


def list_projects(client: Gns3ProvisionClient) -> dict[str, str]:
    existing = client.get("/v3/projects")
    if not isinstance(existing, list):
        raise ValueError("Invalid GNS3 project listing.")
    projects: dict[str, str] = {}
    for item in existing:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        project_id = item.get("project_id")
        if isinstance(name, str) and isinstance(project_id, str):
            projects[name] = project_id
    return projects


def ensure_project_available(
    client: Gns3ProvisionClient, project: str, *, delete_existing: bool = False,
) -> None:
    projects = list_projects(client)
    if project not in projects:
        return
    if not delete_existing:
        raise ValueError(
            f"GNS3 project {project!r} already exists; choose another --project name "
            "or pass --delete to remove it first."
        )
    client.write("DELETE", f"/v3/projects/{projects[project]}")


def build_plan(lab: dict[str, Any], project: str) -> dict[str, Any]:
    nodes = _normalize_nodes(lab)
    links = _normalize_links(lab, {node["node_id"] for node in nodes})
    return {
        "project": project,
        "mode": "dry-run",
        "nodes": [
            {
                "node_id": node["node_id"],
                "name": node["name"],
                "node_type": node["node_type"],
                "image": node["image"],
                "adapter_numbers": node["adapter_numbers"],
                "properties": _node_properties(node),
                "position": {"x": node["x"], "y": node["y"]},
            }
            for node in nodes
        ],
        "links": [
            {
                "link_id": link["link_id"],
                "nodes": [
                    {
                        "node_id": endpoint["node_id"],
                        "name": endpoint["name"],
                        "port_name": endpoint["port_name"],
                        "adapter_number": endpoint["adapter_number"],
                        "port_number": endpoint["port_number"],
                    }
                    for endpoint in link["nodes"]
                ],
            }
            for link in links
        ],
    }


def create_project(
    client: Gns3ProvisionClient, project: str, lab: dict[str, Any],
    *, delete_existing: bool = False,
) -> dict[str, Any]:
    """Create a project with the lab's nodes and links; return the created records."""
    ensure_project_available(client, project, delete_existing=delete_existing)
    nodes = _normalize_nodes(lab)
    links = _normalize_links(lab, {node["node_id"] for node in nodes})
    created = client.write("POST", "/v3/projects", {"name": project})
    project_id = created.get("project_id") if isinstance(created, dict) else None
    if not isinstance(project_id, str) or not project_id:
        raise ValueError("GNS3 did not return a project_id.")

    created_nodes: dict[str, dict[str, Any]] = {}
    for node_info in nodes:
        name = node_info["name"]
        properties = _node_properties(node_info)
        body: dict[str, Any] = {
            "compute_id": "local",
            "name": name,
            "node_type": node_info["node_type"],
            "x": node_info["x"],
            "y": node_info["y"],
        }
        if properties:
            body["properties"] = properties
        node = client.write("POST", f"/v3/projects/{project_id}/nodes", body)
        if not isinstance(node, dict) or not isinstance(node.get("node_id"), str):
            raise ValueError(f"GNS3 did not return a node for {name!r}.")
        created_nodes[node_info["node_id"]] = node

    created_links: dict[str, Any] = {}
    for link in links:
        endpoint_refs = []
        for endpoint in link["nodes"]:
            node = created_nodes[endpoint["node_id"]]
            endpoint_refs.append({
                "node_id": node["node_id"],
                "adapter_number": endpoint["adapter_number"],
                "port_number": endpoint["port_number"],
            })
        payload = client.write("POST", f"/v3/projects/{project_id}/links", {"nodes": endpoint_refs})
        created_links[link["link_id"]] = payload

    return {
        "project": project,
        "project_id": project_id,
        "nodes": created_nodes,
        "links": created_links,
        "created_links": len(created_links),
    }


def apply_lab(args: argparse.Namespace, lab: dict[str, Any]) -> int:
    config = load_dotenv(args.dotenv)
    client = build_provision_client(config)
    plan = build_plan(lab, args.project)
    if not args.apply:
        projects = list_projects(client)
        if args.project in projects:
            if not args.delete:
                raise ValueError(
                    f"GNS3 project {args.project!r} already exists; choose another "
                    "--project name or pass --delete to remove it first."
                )
            plan["delete_existing"] = True
        plan["mode"] = "dry-run"
        plan["existing_projects"] = sorted(projects)
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        print("dry-run only; pass --apply to create the project.", file=sys.stderr)
        return 0

    created = create_project(client, args.project, lab, delete_existing=args.delete)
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
    parser.add_argument(
        "--delete", action="store_true",
        help="Delete an existing project with the same name before creating it",
    )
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
