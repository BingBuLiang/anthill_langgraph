r"""``python -m anthill`` 的唯一转发入口；命令别名见 ``[project.scripts]``。"""

from __future__ import annotations

from anthill.entrypoints.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
