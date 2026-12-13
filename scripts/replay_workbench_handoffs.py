"""Offline Q37 replay. Keep the recorded rejection and isolate one source change."""

import argparse
import asyncio
import json
from dataclasses import replace
from pathlib import Path

from anthill.host.budget import DEFAULT_QUOTAS
from anthill.host.scoping_budget import RESEARCH_SCOPING_LIMITS
from run_p3_stabilization_replay import replay

from anthill.contracts.enums import BudgetResource
from anthill.workbench.projection import material_ranges


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=int, choices=(1, 2, 3))
    parser.add_argument(
        "--root", type=Path, default=Path(".anthill/ctbench/20261212-170548-Q37-workbench")
    )
    parser.add_argument("--output", type=Path, required=True)
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--omit-repeated-searches", action="store_true", help="Run 01 counterfactual only"
    )
    group.add_argument(
        "--original-cap", action="store_true", help="Reproduce the archived 128 KiB Case limit"
    )
    args = parser.parse_args()
    run = args.run
    archive = args.root / f"run-{run:02d}"
    output = args.output / archive.name
    count = {1: 35, 2: 37, 3: 28}[run]

    mapping = {}
    if args.omit_repeated_searches:
        assert run == 1
        mapping = {i - 3: i for i in range(24, count + 1)}
        count -= 3

    def control(wire, step):
        assert run == 2 and step in (1, 2)
        recorded = json.loads((output / "0037-response.json").read_text())
        [call] = recorded["choices"][0]["message"]["tool_calls"]
        arguments = json.loads(call["function"]["arguments"])
        [selection] = arguments["selected"]
        anchor = selection["anchor"]
        payload = json.loads(wire["messages"][-1]["content"])
        [source] = [
            row
            for row in material_ranges(payload)
            if row["device"] == anchor["device"]
            and row.get("command") == "show running-config"
            and anchor["object"] in row["text"].splitlines()
            and anchor["entry"]
            in [
                line.strip()
                for line in row["text"].split(anchor["object"], 1)[1].split("!", 1)[0].splitlines()
            ]
        ]
        anchor["evidence"] = source["evidence_ref"]
        if step == 2:
            [alternative] = arguments["alternatives"]
            assert alternative["hypothesis_ref"] == selection["hypothesis"]
            arguments["alternatives"] = []
        return [("respond", arguments)]

    quotas = {**DEFAULT_QUOTAS, BudgetResource.LLM_CALL: None}
    if args.original_cap:
        quotas[BudgetResource.MODEL_RAW_BYTES] = 128 * 1024
    asyncio.run(
        replay(
            argparse.Namespace(
                archive=archive,
                run_dir=output,
                model="deepseek-flash",
                capture_root=Path("CTBench_question/37"),
                disable_query_reuse=False,
                no_case_deadline=True,
                stop_after=count,
                continuation=control,
                recorded_sequence=mapping,
                quotas=quotas,
                # The SDK uses MockTransport. Endpoint identity determines tool constraints.
                provider_config={
                    "OPENAI_API_KEY": "offline-fixture",
                    "OPENAI_BASE_URL": "https://api.deepseek.com",
                    "ANTHILL_DEEPSEEK_THINKING": "false",
                },
                scoping_limits=replace(RESEARCH_SCOPING_LIMITS, max_calls=24, wide_topology=True),
            )
        )
    )


if __name__ == "__main__":
    main()
