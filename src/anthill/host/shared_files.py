"""Read-only Host publications shared between serialized DSH actions."""

import json
from html import escape


def table_line(values):
    cells = [
        escape(str(v)).replace("|", "&#124;").replace("\n", " ").replace("\r", " ") for v in values
    ]
    return "| " + " | ".join(cells) + " |"


def observation_paths(workspace):
    paths = {
        (row.device, row.command, row.outputs[0].digest): (path, row.observation_id)
        for path, row in workspace.files.items()
    }

    def lookup(row, digest):
        path, current = paths.get((row.device, row.command, digest), (None, None))
        if workspace.static or current == row.observation_id:
            return path
        return None

    return lookup


class SharedFiles:
    def __init__(self, root):
        self.root = root
        root.mkdir()
        self.mounts = set()
        self.published = set()

    def attach(self, folder):
        if folder in self.mounts:
            return
        folder.mkdir(exist_ok=True)
        for path in self.published:
            (folder / path.name).hardlink_to(path)
        self.mounts.add(folder)

    def write_json(self, name, data):
        self.publish(f"{name}.json", json.dumps(data, ensure_ascii=False, indent=2).encode())

    def publish(self, filename, body):
        path = self.root / filename
        if path.exists() and path.read_bytes() == body:
            return
        pending = self.root / ".pending"
        pending.write_bytes(body)
        pending.chmod(0o444)
        pending.replace(path)
        self.published.add(path)
        for folder in self.mounts:
            link = folder / ".pending"
            link.hardlink_to(path)
            link.replace(folder / path.name)
