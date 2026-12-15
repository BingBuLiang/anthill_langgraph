"""Full-run metrics retain source steps for drill-down."""

from collections import Counter, defaultdict


def analyze(events):
    agents = defaultdict(
        lambda: dict(calls=[], reads=[], tokens=Counter(), missing=[], writes=defaultdict(list))
    )
    commands = defaultdict(list)
    messages = {k: [] for k in ("REQUEST", "REPORT", "INFORM", "HANDOFF")}
    runs, duplicates, failures, evolution = [], [], [], []
    last = None
    counts = Counter()
    quiet = []
    for e in events:
        i, p = e["step"], e["raw"].get("payload", e["raw"])
        a = agents[e["agent"]]
        if e["kind"] in ("llm_started", "provider_request"):
            a["calls"].append(i)
            quiet.append(i)
        if e["kind"] in ("llm_finished", "provider_response"):
            usage = p.get("usage") or {}
            if e["kind"] == "provider_response":
                total, prompt = p.get("usage_tokens"), p.get("prompt_tokens")
                usage = dict(
                    total_tokens=total,
                    prompt_tokens=prompt,
                    completion_tokens=total - prompt
                    if total is not None and prompt is not None
                    else None,
                )
            if usage.get("total_tokens") is None:
                a["missing"].append(i)
            a["tokens"].update(
                {
                    k: usage.get(k) or 0
                    for k in ("prompt_tokens", "completion_tokens", "total_tokens")
                }
            )
        physical = e.get("physical", p.get("physical_reads"))
        if "read" in e and physical:
            key = " · ".join(v or "未记录" for v in e["read"])
            a["reads"].extend([i] * physical)
            if last == key:
                duplicates.append(i)
            commands[key].extend([i] * physical)
            last = key
        p = e.get("mail", p)
        if p.get("primitive") in messages:
            messages[p["primitive"]].append(i)
        if e.get("failure"):
            failures.append(i)
        for change in e["changes"]:
            group = change["group"]
            a["writes"][group + "/" + change["op"]].append(i)
            counts[group] += int(change["op"] == "add") - int(change["op"] == "remove")
        if e["changes"]:
            evolution.append([i, counts.copy()])
        if any(c["group"] != "span" for c in e["changes"]):
            if len(quiet) > 3:
                runs.append(quiet[:-1])
            quiet = []
    if len(quiet) >= 3:
        runs.append(quiet)
    return dict(
        agents=agents,
        commands=commands,
        messages=messages,
        failures=failures,
        evolution=evolution,
        duplicates=duplicates,
        runs=runs,
    )
