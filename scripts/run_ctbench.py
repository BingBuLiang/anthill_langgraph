"""Compatibility entry for indexed CTBench replay; no legacy Q1/raw-output fallback."""

if __package__:
    from .run_ctbench_indexed import main
else:
    from run_ctbench_indexed import main


if __name__ == "__main__":
    raise SystemExit(main())
