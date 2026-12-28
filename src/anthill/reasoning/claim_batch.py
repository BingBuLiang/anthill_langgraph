"""Select a valid update_claim delta before the single graph commit."""

from collections import Counter, defaultdict
from hashlib import sha256
from json import dumps
from re import fullmatch

from pydantic import ValidationError

from anthill.contracts.references import ReferenceIssue
from anthill.reasoning.proposals import ClaimRelation, ClaimUpdate, DirectEvidenceRelation


def _path(parts):
    return "".join(f"[{p}]" if isinstance(p, int) else "." + p for p in parts)


def _cycles(state, commit, fields):
    """Only a new GROUNDS edge closing a path at these exact versions is illegal."""
    parents = defaultdict(set)
    current = {**state.claims, **{c.ref: c for c in commit.claims}}
    for edge in (*state.active_relations, *commit.relations):
        if (
            edge.relation == "GROUNDS"
            and edge.ref not in state.retracted
            and edge.source.ref in current
            and current[edge.source.ref].version == edge.source.version
        ):
            parents[edge.target].add(edge.source)
    existing = set(state.relations)
    for edge in commit.relations:
        if (
            edge in existing
            or edge.relation != "GROUNDS"
            or not edge.source.ref.startswith("claim:")
        ):
            continue
        pending, seen = [edge.source], set()
        while pending:
            pin = pending.pop()
            if pin == edge.target:
                yield fields[edge]
                break
            if pin not in seen:
                seen.add(pin)
                pending.extend(parents[pin])


class ClaimBatch:
    def __init__(self, arguments):
        self.digest = sha256(dumps(arguments, sort_keys=True).encode()).hexdigest()
        self.fields = {}
        self.rows = {}
        self.links = {}
        self.items = []
        self.errors = []
        self.names = {}
        claims = arguments.get("claims", [])
        direct = arguments.get("relations", [])
        if (
            arguments.keys() - {"claims", "relations"}
            or not isinstance(claims, list)
            or not isinstance(direct, list)
            or not (claims or direct)
        ):
            raise ValueError(
                "Supply only claims and/or relations as arrays, with at least one item."
            )
        count = len(direct) + sum(
            len(c["relations"])
            for c in claims
            if isinstance(c, dict) and isinstance(c.get("relations"), list)
        )
        if len(claims) > 8 or count > 16:
            raise ValueError("Supply at most 8 Claims and 16 total directional relations.")
        names = Counter(
            c["name"] for c in claims if isinstance(c, dict) and isinstance(c.get("name"), str)
        )
        refs = Counter(
            c["ref"].partition("@")[0]
            for c in claims
            if isinstance(c, dict) and isinstance(c.get("ref"), str)
        )
        for i, raw in enumerate(claims):
            path = f"claims[{i}]"
            item: dict = {"index": i}
            self.items.append(item)
            if isinstance(raw, dict):
                name, ref = raw.get("name"), raw.get("ref")
                if isinstance(name, str):
                    self.names["local:" + name] = i
                    item["name"] = name
                    if names[name] > 1 or "ref" in raw or fullmatch(r"[CEHO][0-9]+", name):
                        self.fail(
                            i,
                            path + ".name",
                            "Use a unique name distinct from IDs. Omit name on edits.",
                        )
                        continue
                if isinstance(ref, str) and refs[ref.partition("@")[0]] > 1:
                    self.fail(i, path + ".ref", "Combine edits of the same Claim into one item.")
                    continue
                if isinstance(raw.get("relations"), list):
                    links = self.parse_links(raw["relations"], i)
                    raw = dict(raw, relations=links)
                    if set(raw) == {"ref", "relations"} and not links and item.get("relations"):
                        item["status"] = "FAILED"
                        continue
            try:
                self.rows[i] = ClaimUpdate.model_validate(raw)
            except ValidationError as error:
                issue = error.errors()[0]
                suffix = _path(issue["loc"])
                message = issue["msg"]
                if suffix == ".ref":
                    message = (
                        "Copy the current delivered Claim version (C1@1) or omit ref to create."
                    )
                elif not suffix and isinstance(raw, dict) and "ref" not in raw:
                    suffix = ".statement" if not raw.get("statement") else ".sources"
                self.fail(i, path + suffix, message)
        self.direct = []
        self.parse_links(direct, None)

    def parse_links(self, raw, i):
        model = DirectEvidenceRelation if i is None else ClaimRelation
        results = self.direct if i is None else self.items[i].setdefault("relations", [])
        prefix = "" if i is None else f"claims[{i}]."
        valid = []
        for j, value in enumerate(raw):
            path = f"{prefix}relations[{j}]"
            results.append({"index": j})
            try:
                link = model.model_validate(value)
            except ValidationError as error:
                issue = error.errors()[0]
                if i is None and issue["loc"] == ("source",) and isinstance(issue["input"], str):
                    self.fail(
                        (i, j),
                        path + ".source",
                        "Top-level links require an Evidence ID (E1). For a Claim, use "
                        "claims[].ref with nested relations. For an observation, first "
                        "record_evidence on the relevant lines.",
                        reference=issue["input"],
                    )
                else:
                    self.fail((i, j), path + _path(issue["loc"]), issue["msg"])
                continue
            if not (
                fullmatch(r"(?:claim|hyp):[^@]+@[1-9][0-9]*", link.target)
                or i is not None
                and link.target.startswith("local:")
            ):
                self.fail(
                    (i, j),
                    path + ".target",
                    "Use an exact delivered Claim or assigned Hypothesis version.",
                    reference=link.target,
                )
                continue
            self.links[i, j] = link
            valid.append(link)
        return valid

    def result(self, key):
        if isinstance(key, int):
            return self.items[key]
        i, j = key
        return (self.direct if i is None else self.items[i]["relations"])[j]

    def fail(self, key, path, message, *, blocked=False, **details):
        self.result(key)["status"] = "BLOCKED" if blocked else "FAILED"
        self.errors.append(dict(path=path, message=message, **details))
        if isinstance(key, int):
            self.rows.pop(key, None)
            for j, row in enumerate(self.items[key].get("relations", [])):
                if self.links.pop((key, j), None):
                    row["status"] = "BLOCKED"
        else:
            self.links.pop(key, None)

    def check_ref(self, key, path, ref):
        if ref.startswith("local:"):
            if ref not in self.names:
                self.fail(
                    key,
                    path,
                    "Define this name in this call or use a delivered Claim version.",
                    reference=ref,
                )
            elif self.names[ref] not in self.rows:
                self.fail(
                    key,
                    path,
                    "Blocked by an unsuccessful Claim. Repair that dependency first.",
                    blocked=True,
                    reference=ref,
                )
        elif ref.startswith(("claim:", "hyp:")) and not fullmatch(r"claim:[^@]+@[1-9][0-9]*", ref):
            self.fail(
                key,
                path,
                "Use an exact Claim version or factual evidence, not a hypothesis.",
                reference=ref,
            )

    def compile(self):
        # Propagate failed prerequisites, including forward references, before binding IDs.
        while True:
            size = len(self.rows)
            for i, row in list(self.rows.items()):
                for j, ref in enumerate(row.sources):
                    self.check_ref(i, f"claims[{i}].sources[{j}]", ref)
                    if i not in self.rows:
                        break
            if len(self.rows) == size:
                break
        for (i, j), link in list(self.links.items()):
            if link.target.startswith("local:"):
                self.check_ref((i, j), f"claims[{i}].relations[{j}].target", link.target)
        for i, row in list(self.rows.items()):
            if row.ref and not (row.statement or row.sources or any(k == i for k, _ in self.links)):
                self.rows.pop(i)
                self.items[i]["status"] = "FAILED"

        claims, relations, inline = [], [], {}
        indices = {i: n for n, i in enumerate(self.rows)}
        for row in self.rows.values():
            item = row.model_dump(
                mode="json", exclude_unset=True, exclude={"name", "relations", "sources"}
            )
            if row.sources:
                item["basis_refs"] = list(row.sources)
            if row.name:
                item["ref"] = "local:" + row.name
            claims.append(item)
        for (i, _), link in self.links.items():
            if i is None:
                source = link.source
            else:
                index = indices[i]
                inline[len(relations)] = index
                source = claims[index].get("ref")
            relations.append(
                dict(
                    source_ref=source,
                    target_ref=link.target,
                    relation=link.relation,
                    reason=link.reason,
                )
            )
        return {"claims": claims, "relations": relations}, inline

    def stage(self, state, stage, validate, content_details, bind_version):
        cycles = []
        conflicts = []

        def bind(ref, field, version, kind):
            try:
                bind_version(ref, field, version, kind)
            except ReferenceIssue as error:
                # A pending edit may itself fail. Defer rejection of its previous
                # version until that edit passes validation, never publish a rebind.
                old = state.claims.get(ref.partition("@")[0])
                if error.code != "CLAIM_STALE" or not old or ref != f"{old.ref}@{old.version}":
                    raise
                conflicts.append(error)

        def check(commit, fields):
            cycles.extend(_cycles(state, commit, fields))
            if cycles:
                raise ReferenceIssue(
                    "CLAIM",
                    "CYCLE",
                    cycles[0],
                    "",
                    guidance="Remove circular factual dependencies.",
                )
            validate(commit, fields)
            if conflicts:
                raise conflicts[0]
            self.fields = fields

        # stage_cognition publishes only after all checks pass. Each retry removes
        # at least one bad item; no intermediate attempt touches the journal.
        while self.rows or self.links:
            data, inline = self.compile()
            if not self.rows and not self.links:
                break
            rows, links = list(self.rows), list(self.links)
            conflicts.clear()
            try:
                return stage(
                    data,
                    bind_version=bind,
                    inline_claim_sources=inline,
                    validate_relations=check,
                    strict_claim_batch=True,
                )
            except ReferenceIssue as error:
                if error.code == "CLAIM_CYCLE":
                    for field in cycles:
                        i = rows[int(field.split("[")[1].split("]")[0])]
                        if i in self.rows:
                            self.fail(
                                i,
                                f"claims[{i}]."
                                + field.split("].", 1)[1].replace("basis_refs", "sources"),
                                error.guidance,
                            )
                    cycles.clear()
                    continue
                match = fullmatch(r"(claims|relations)\[(\d+)\](.*)", error.field)
                if not match:
                    raise
                group, number, suffix = match.groups()
                if group == "claims":
                    key = rows[int(number)]
                    path = f"claims[{key}]" + suffix.replace("basis_refs", "sources")
                else:
                    key = i, j = links[int(number)]
                    path = ("" if i is None else f"claims[{i}].") + f"relations[{j}]"
                    if i is None or suffix != ".source_ref":
                        path += suffix.removesuffix("_ref")
                extra = {}
                if error.code == "EVIDENCE_CONTENT_REQUIRED":
                    extra = content_details(error.ref)
                if "current_ref" in error.details:
                    extra["current_ref"] = error.details["current_ref"]
                if error.ref and ("@" in error.ref or not error.ref.startswith(("claim:", "hyp:"))):
                    extra["reference"] = error.ref
                guidance = error.guidance
                if error.code == "COGNITION_MATERIAL_NOT_DELIVERED" and fullmatch(
                    r"[CH]\d+(@\d+)?", error.ref
                ):
                    guidance = "Use a delivered Claim (C1@1), never a hypothesis."
                elif error.code == "COGNITION_MATERIAL_NOT_DELIVERED":
                    guidance = (
                        "Verify the Evidence ID. For an observation use record_evidence "
                        "on its relevant lines. Reuse a grounded Claim or leave unresolved. "
                        "Never substitute unrelated evidence."
                    )
                self.fail(key, path, guidance, **extra)

    def feedback(self, commit=None, prior=None, edges=(), retracted=()):
        added = set(commit.relations) - set(edges) if commit else set()
        refs = []
        if commit:
            assert prior is not None
            for i, obj in zip(self.rows, commit.claims, strict=True):
                ref = f"{obj.ref}@{obj.version}"
                refs.append(ref)
                changed = prior.get(obj.ref) != obj or any(
                    e.target.ref == obj.ref and e.relation == "GROUNDS" for e in added
                )
                self.items[i].update(ref=ref, status="SUCCESS" if changed else "UNCHANGED")
            keys = list(self.links)
            for key in keys:
                self.result(key)["status"] = "UNCHANGED"
            for edge in added:
                field = self.fields[edge]
                if field.startswith("relations["):
                    key = i, j = keys[int(field.split("[")[1].split("]")[0])]
                    self.result(key)["status"] = "SUCCESS"
                    if i is not None:
                        self.items[i]["status"] = "SUCCESS"
        changed = bool(added) or any(x["status"] == "SUCCESS" for x in self.items)
        status = "RECORDED" if changed else "UNCHANGED"
        if self.errors:
            status = "PARTIAL_SUCCESS" if commit else "FAILED"
        result: dict = dict(
            status=status, claims=refs, relations_added=len(added), items=self.items
        )
        if self.direct:
            result["relations"] = self.direct
        if self.errors:
            result.update(
                errors=self.errors,
                message="Reuse returned refs. Retry only failed or blocked items and links.",
            )
        if commit and any(edge.ref in retracted for edge in commit.relations):
            result["message"] = (
                result.get("message", "") + " Previously retracted links remain inactive."
            ).strip()
        return result
