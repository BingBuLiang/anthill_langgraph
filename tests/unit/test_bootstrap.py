r"""模块入口：``python -m anthill`` 与 ``anthill doctor`` 走同一段逻辑。"""

from anthill.__main__ import main
from anthill.entrypoints.cli import main as cli_main


def test_module_entry_forwards_to_cli(capsys) -> None:
    assert main(["doctor"]) == 0

    out = capsys.readouterr().out
    assert out.startswith("Python: ")


def test_module_entry_and_console_script_share_one_entry() -> None:
    assert main is cli_main
