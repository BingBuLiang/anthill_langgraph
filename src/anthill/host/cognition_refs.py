"""Translate task-local cognition IDs at the Agent boundary, without choosing a version."""

from json import dumps
from re import fullmatch, sub

from anthill.contracts.base import strict_json
from anthill.contracts.errors import ContractViolation
from anthill.host.history import delivered_messages
from anthill.reasoning.graph import load_task_graph

_FIELDS = {
    "ref", "version_ref", "revise", "source", "target", "sources", "references", "refs",
    "hypothesis", "hypotheses", "hypothesis_refs", "alternative_hypotheses", "claims",
    "material_refs", "source_pins", "source_only_refs", "unavailable_dependencies_of",
    "unavailable_refs", "unavailable_targets", "open_hypotheses", "invalid_refs",
    "report_targets", "current_ref", "reference", "basis", "current", "previous",
}


def _translate(value, ids, field="", *, public=False):
    def pin(text):
        base, mark, version = text.partition("@")
        if not public and not fullmatch(r"[CH][1-9][0-9]*@[1-9][0-9]*", text):
            return text
        return ids.get(base, base) + mark + version

    if isinstance(value, list):
        return [_translate(v, ids, field, public=public) for v in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            name = pin(key) if field in {"reports", "reviews"} else key
            if name in result:
                if public:
                    # A rejected call can contain both spellings of the same key.
                    return value
                raise ContractViolation("DUPLICATE_REPORT_TARGET")
            if (public and key == "content" and value.get("role") == "assistant"
                    and isinstance(item, str)):
                # Older replies can quote a version inline. Keep raw observations verbatim.
                result[key] = sub(r"\b(?:claim|hyp):[0-9a-f]{32}@[1-9][0-9]*\b",
                                  lambda m: pin(m[0]), item)
            elif public and key == "source_revision":
                result[key] = item
            elif (public and isinstance(item, str) and ("claim:" in item or "hyp:" in item)
                  and (key == "arguments" or
                       (key == "content" and value.get("role") in {"tool", "user"}))):
                # Native tool arguments, results and historical events are JSON strings.
                try:
                    parsed = strict_json(item)
                    shown = _translate(parsed, ids, public=True)
                except (ValueError, RecursionError):
                    result[key] = item
                    continue
                result[key] = (dumps(shown, ensure_ascii=False, separators=(",", ":"))
                               if shown != parsed else item)
            else:
                result[name] = _translate(item, ids, key, public=public)
        return result
    if isinstance(value, str) and field in _FIELDS:
        return pin(value)
    if public and isinstance(value, str) and field in {
        "field", "field_path", "guidance", "next_step", "message", "repair",
    }:
        return sub(r"\b(?:claim|hyp):[0-9a-f]{32}\b", lambda m: ids.get(m[0], m[0]), value)
    return value


def public_refs(value, aliases):
    return _translate(value, aliases, public=True) if aliases else value


def disclosed_ids(tx, case_id, actor, events=()):
    """A reader without a task knows only explicitly shared statements, in receipt order."""
    groups = [pins for _, pins in delivered_messages(tx, case_id, actor)]
    groups.extend(event.get("message", {}).get("references", ()) for event in events)
    aliases = {}
    counts = {"claim": 0, "hyp": 0}
    for pins in groups:
        for pin in pins:
            ref = pin.partition("@")[0]
            kind = ref.partition(":")[0]
            if kind in counts and ref not in aliases:
                counts[kind] += 1
                aliases[ref] = kind[0].upper() + str(counts[kind])
    return aliases


def bind_refs(tx, case_id, actor, name, args):
    """Expand only reference fields. Existing domain checks still require exact receipts."""
    if name not in {
        "record_claims", "record_hypotheses", "revise_hypothesis", "read_cli", "recall_context",
        "request", "inform", "report", "update_ledger", "save_diagnosis",
    }:
        return args
    if name == "read_cli" and not args.get("hypothesis_refs"):
        return args
    state = load_task_graph(tx, case_id, actor)
    if state:
        ids = state.communication_ids()
    elif name == "recall_context":
        ids = {short: ref for ref, short in disclosed_ids(tx, case_id, actor).items()}
    else:
        return args
    if name == "read_cli" and isinstance(args.get("hypothesis_refs"), list):
        args = dict(args, hypothesis_refs=[
            ids.get(ref, ref) if isinstance(ref, str) else ref for ref in args["hypothesis_refs"]
        ])
    return _translate(args, ids)
