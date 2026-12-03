"""
CTBench replay driver for ADAPT.

ADAPT's native (simulation/test) modes cannot talk to the CTBench fault
localization environment, so this module provides a *read-only* adapter:

* It loads the **reference CTBench simulator** (``server_clean_c.py``) as a
  plain module — the same code the benchmark scorer runs — without starting a
  web server.  This guarantees identical command canonicalization, CLI error
  text and file lookup semantics as the scoring environment.
* It exposes :meth:`CTBenchResolver.resolve(device, command) -> str` which
  returns the exact same ``result`` string the replay HTTP API would return
  for ``POST /ip/api/agent/execute``.

Only ADAPT-side code is added here; the underlying reference module is imported
read-only and never modified.
"""

from __future__ import annotations

import importlib.util
import logging
import os
from pathlib import Path

logger = logging.getLogger("ctbench_driver")


def default_data_root() -> Path:
    """Locate the CTBench question data directory.

    Resolution order:
      1. $CTBENCH_DATA_ROOT (set it to point at your CTBench_question dir).
      2. ``<repo>/CTBench_question``, where ``repo`` is the ancestor holding
         both ``adapt_ctbench/`` and ``CTBench_question/`` (i.e. the
         anthill_langgraph checkout root).
    Raise a clear error if neither exists so the user can set the variable.
    """
    env = os.getenv("CTBENCH_DATA_ROOT")
    if env:
        return Path(env)
    here = Path(__file__).resolve()
    # adapt_ctbench/ is expected to live at <repo>/adapt_ctbench/
    for cand in (here.parents[1] / "CTBench_question", here.parent / "CTBench_question"):
        if (cand / "server_clean_c.py").exists():
            return cand
    raise FileNotFoundError(
        "CTBench question data not found. Set CTBENCH_DATA_ROOT to the directory "
        "that holds q1_full_question_information.json and server_clean_c.py "
        "(e.g. your anthill_langgraph/CTBench_question)."
    )

# Devices in CTBench Q1 that are *not* network gear (Linux hosts / servers).
# They use Linux CLI, which is outside the scope of this diagnosis.
_LINUX_ONLY = False  # reserved


class CTBenchResolver:
    """Offline CTBench replay resolver (mirrors the scoring server behaviour)."""

    def __init__(
        self,
        question: int = 1,
        data_root: str | os.PathLike | None = None,
        server_source: str | os.PathLike | None = None,
    ) -> None:
        self.question = str(question)
        self.data_root = Path(data_root or os.getenv("CTBENCH_DATA_ROOT") or default_data_root())
        server = Path(
            server_source
            or os.getenv("CTBENCH_SERVER_SOURCE")
            or self.data_root / "server_clean_c.py"
        )
        if not server.exists():
            raise FileNotFoundError(
                f"CTBench reference server module not found: {server}. "
                "Set CTBENCH_SERVER_SOURCE (or CTBENCH_DATA_ROOT) in .env."
            )

        # --- Load the reference simulator as a module (no HTTP, no edits) ---
        spec = importlib.util.spec_from_file_location("ctbench_simulator", server)
        if spec is None or spec.loader is None:  # pragma: no cover
            raise ImportError(f"Could not load CTBench reference module from {server}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        # Point the reference module at the real question data and re-preload.
        module.TXT_FILE_DIRECTORY = str(self.data_root.resolve())
        module.COMMAND_CACHE.clear()
        module.QUESTION_DIRS.clear()
        count = module._preload_command_outputs(module.TXT_FILE_DIRECTORY)
        if not count:
            raise RuntimeError(f"No CTBench command captures loaded from {self.data_root}")
        module.QUESTION_DIRS = {k.split("/", 1)[0] for k in module.COMMAND_CACHE}

        self._m = module
        self.vendor_map = dict(module.DEVICE_VENDOR_MAP)
        self.cache: dict[str, str] = dict(module.COMMAND_CACHE)
        self._limits = getattr(module, "_QUESTION_LIMITS_CONFIG", {}) or {}

        # Per-question index for fast membership checks.
        prefix = f"{self.question}/"
        self.question_cache = {
            k: v for k, v in self.cache.items() if k.startswith(prefix)
        }
        self.devices = sorted({k.split("/")[1] for k in self.question_cache})
        self.q_dir = self.question if self.question in module.QUESTION_DIRS else "others"

    # ------------------------------------------------------------------ utils
    @property
    def device_list_text(self) -> str:
        """Comma separated device list as exposed by the replay API."""
        return ", ".join(self.devices)

    def vendor(self, device: str) -> str:
        return self.vendor_map.get(device, "huawei")

    def prompt_prefix(self, device: str, vendor: str | None = None) -> str:
        vendor = vendor or self.vendor(device)
        return f"<{device}>" if vendor in ("huawei", "h3c") else f"{device}#"

    def facts(self, device: str) -> dict:
        """Netmiko-shaped device facts for the workflow (no SSH required)."""
        vendor = self.vendor(device)
        return {
            "hostname": device,
            "vendor": vendor,
            "model": "ctbench-replay",
            "os": vendor,
            "os_version": "V800R023",
            "serial_number": "CTBENCH",
            "uptime": 0,
            "interface_list": [],
            "fqdn": f"{device}.example.com",
            "reachable": True,
            "errors": [],
        }

    # -------------------------------------------------------------- resolution
    def resolve(self, device: str, command: str) -> str:
        """Resolve ``command`` on ``device`` to the exact replay `result` text."""
        vendor = self.vendor(device)
        command = command.strip()
        if not command:
            return "ERROR: Empty command."

        # Optional per-question no-permission list (mirrors the server).
        q_key = f"question_{self.question}"
        no_perm = self._limits.get(q_key, {}).get("no_permission", {})
        if command in no_perm and device in no_perm[command]:
            return "Error: No permission to perform the operation"

        # State-machine parse => canonical command (mirror of the server).
        command_for_parse = command.replace("|", " | ")
        words = command_for_parse.split()
        tree = self._m.VENDOR_TREES.get(vendor, self._m.COMMAND_TREE_HUAWEI)
        status, error_idx, canonical = self._m.walk_tree(words, tree)

        prompt = self.prompt_prefix(device, vendor)
        if status != "valid":
            return self._m.generate_cli_error(vendor, device, command, status, error_idx)

        safe_filename = (
            canonical.replace("/", "_")
            .replace("\\", "_")
            .replace("..", "")
            .replace(" ", "_")
        )
        cache_key = f"{self.q_dir}/{device}/{safe_filename}.txt"
        content = self.cache.get(cache_key)

        if content is None:
            # Mirrors the server's simulated business-logic error for a valid
            # command whose capture file does not exist on this device.
            cmd_lower = command.lower()
            if "vpn-instance" in cmd_lower or "vrf" in cmd_lower:
                fake_error = "Info: The VPN instance does not exist."
            elif "interface" in cmd_lower:
                fake_error = "Error: The interface does not exist."
            elif "policy-name" in cmd_lower:
                fake_error = "Error: The specified policy does not exist or is inactive."
            else:
                fake_error = "Error: Failed to retrieve data or resource unavailable."
            logger.warning("CTBench resource missing: %s | %s | canonical=%s", device, command, canonical)
            return f"{prompt} {command}\n{fake_error}"

        return f"{prompt} {command}\n{content}"


def split_device(command: str, default_device: str) -> tuple[str, str]:
    """Extract an explicit ``Hostname::command`` target from a command string.

    ADAPT is single-device; this lets the planner pin a command to another
    device when it wants to cross-check (e.g. ``Core_SW_02::display vrrp verbose``).
    Without a prefix, ``default_device`` is used.
    """
    if "::" in command:
        head, _, tail = command.partition("::")
        if head.strip() and tail.strip():
            return head.strip(), tail.strip()
    return default_device, command.strip()
