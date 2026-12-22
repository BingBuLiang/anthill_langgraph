# ADAPT CTBench baseline

This directory adapts [Cisco ADAPT](https://github.com/cisco-ie/adapt) for CTBench
offline device replay. The upstream MIT license is in [LICENSE](LICENSE). ADAPT
may use a configured remote model; CTBench mode does not contact network devices.

## Run locally

Install the dependencies in a dedicated environment (see
[environment notes](requirements_ctbench_NOTES.md)). Configure any model
credentials in a local, untracked .env. Provide an authorized CTBench data
pack locally, either next to this directory or through --data-root and
--question-json. Do not commit the data or generated outputs.

    python run_ctbench_q1.py --question 1 --max-steps 8 --out qa_runs --trace
    python run_ctbench_q1.py --dry-run --question 1 --primary-device <replay-host>
    python run_ctbench_q1.py --result-json <saved-workbench-results.json> --out qa_runs

The offline probe requires an explicit replay hostname. Normal diagnosis does
not assign a faulty device in advance: the model receives the question text
and generic replay instructions. Explicit Hostname::command requests are never
redirected to another device. Missing captures are not evidence of absence.

Scoring uses only the unchanged final result_summary.root_cause. This is a
local, case-sensitive exact-triple score, not a claim of official evaluator
parity. The standard answer is read only after diagnosis; it is not model
input. Trace mode writes timestamped JSON, JSONL, and a readable Markdown
timeline to a unique local run directory. It does not change diagnosis logic.

Run the offline regression suite from this directory. Set SMALL_MODEL,
LARGE_MODEL, and REASONER_MODEL to test before starting Python; this uses
PydanticAI's local test backend without model credentials.

    python -m unittest discover -s tests -p "test_ctbench*.py"
