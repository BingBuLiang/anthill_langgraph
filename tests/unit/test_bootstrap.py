from anthill.__main__ import main


def test_bootstrap(capsys) -> None:
    main()
    assert "RCA development environment ready" in capsys.readouterr().out
