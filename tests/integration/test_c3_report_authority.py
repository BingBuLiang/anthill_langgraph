"""Reject the retired repair command before opening storage."""


import pytest


def test_legacy_repair_cli_is_rejected_before_opening_a_database(tmp_path):
    from anthill.entrypoints.cli import build_parser

    path = tmp_path / "unused.sqlite3"
    with pytest.raises(SystemExit) as error:
        build_parser().parse_args(["repair", "--state-db", str(path)])
    assert error.value.code == 2
    assert not path.exists()
