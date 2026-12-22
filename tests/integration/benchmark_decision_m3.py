"""M3 timings. PYTHONPATH=src:. python tests/integration/benchmark_decision_m3.py."""

import asyncio
import json
from collections import Counter
from contextlib import nullcontext
from dataclasses import replace
from functools import partial
from hashlib import sha256
from math import ceil
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch

from test_decision_capacity import CASE, Offline

from anthill.context.checkpoint import prepare
from anthill.context.projection import load_context, model_input, validate_projection
from anthill.evidence.raw_outputs import RawOutputStore

REPEATS = 7


def sample(host, tx, project, trials):
    data = Counter(unrelated=0)
    size = len(host.inputs.authorized)
    before = size if project is not host.project else 6

    def measure(context):
        start = perf_counter_ns()
        cost = host.measure(context)
        data["measure"] += perf_counter_ns() - start
        data["measurements"] += 1
        if not trials:
            return cost
        # One light trial, then fixed stage 3 pressure. Measure wire bytes on every trial.
        history = context["projection"]["native_history"]
        folded = before - sum(m["role"] == "assistant" for m in history)
        return replace(
            cost, tokens=500 if folded >= trials else 1200 - folded, hard=1100, work=1000
        )

    def scan(sql):
        if "FROM model_turns" in sql and "ORDER BY rowid" in sql:
            data["history"] += 1
        if "FROM diagnosis_events WHERE case_id = " in sql and "ORDER BY sequence" in sql:
            data["journal"] += 1
        if "FROM diagnosis_events" in sql and "json_each" in sql and "response" in sql:
            data["responses"] += 1

    verified = RawOutputStore._verified

    def read(archive, digest, length, *args, **kwargs):
        start = perf_counter_ns()
        raw = verified(archive, digest, length, *args, **kwargs)
        data["archive"] += perf_counter_ns() - start
        data["reads"] += 1
        data["bytes"] += len(raw)
        if digest != sha256(b"a" * 4096).hexdigest():
            data["unrelated"] += 1
        return raw

    tx._db.set_trace_callback(scan)
    auth, resolve = host.hooks["authorize"], host.hooks["resolve"]
    try:
        with patch.object(RawOutputStore, "_verified", read):
            start = perf_counter_ns()
            context = load_context(tx, CASE, host.actor, host.roles, auth, resolve, project)
            loaded = perf_counter_ns()
            result = prepare(tx, CASE, host.actor, context, project, measure)
            built = perf_counter_ns()
            visible = model_input(result)
            validate_projection(
                tx, CASE, host.actor, result["owner"], visible, resolve, auth, project
            )
            end = perf_counter_ns()
    finally:
        tx._db.set_trace_callback(None)
    data.update(
        load=loaded - start,
        adapt=built - loaded - data["measure"],
        validate=end - built,
        total=end - start,
    )
    revision = result["projection"]["source_revision"]
    assert revision["presentation"]["resident"] == [["O1", "stdout", 0, 4096, "window:O1:0:4096"]]
    assert data["measurements"] == (trials + 3 if trials else 1), data
    return data


def summarize(rows):
    summary = {}
    for key in rows[0]:
        values = sorted(row[key] for row in rows)
        if key in ("load", "adapt", "validate", "total", "measure", "archive"):
            summary[key] = [
                round(n / 1e6, 3) for n in (median(values), values[ceil(0.95 * len(values)) - 1])
            ]
        else:
            assert len(set(values)) == 1
            summary[key] = values[0]
    return summary


async def run(path):
    for length in (10, 40, 100):
        host = Offline(path / f"{length}.db", [None] * (length - 1), reads=range(length - 1))
        host.record(data=b"a" * 4096)
        host.record(oid="O2", data=b"unrelated")
        last = await host.call(byte_range=[0, 4096])
        assert last["outcome"] == "EXECUTED"
        # Unknown revision prevents duplicate collapsing; only the latest read is unconfirmed.
        host.inputs = replace(
            host.inputs,
            deliveries=tuple(host.proofs),
            revisions={},
            authorized=host.inputs.authorized | {last["turn"]},
        )
        baseline = partial(host.project, decision_source=None)
        for trials in (0, 1, 4) if length == 40 else (0,):
            for mode, project in (("baseline", baseline), ("M2", host.project)):
                for cold in (True, False):
                    rows = []
                    with nullcontext() if cold else host.store.transaction() as shared:
                        for _ in range(REPEATS + int(not cold)):
                            with host.store.transaction() if cold else nullcontext(shared) as tx:
                                tx._db.execute("SAVEPOINT sample")
                                rows.append(sample(host, tx, project, trials))
                                tx._db.execute("ROLLBACK TO sample")
                                tx._db.execute("RELEASE sample")
                    print(
                        json.dumps(
                            dict(
                                turns=length,
                                trials=trials,
                                mode=mode,
                                cold=cold,
                                samples=REPEATS,
                                **summarize(rows[-REPEATS:]),
                            )
                        ),
                        flush=True,
                    )


if __name__ == "__main__":
    with TemporaryDirectory() as root:
        asyncio.run(run(Path(root)))
