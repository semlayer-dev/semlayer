# SPDX-License-Identifier: FSL-1.1-ALv2
"""One person's annotations over a layer they do not own.

An analyst with a read-only layer still knows things about it. What they know
lives in a small file of its own (SPEC.md 2.15), kept in `$SEMLAYER_HOME` and
never in anybody's repository unless they put it there. This module finds that
file, checks that it is about the layer in hand, lays it over the layer for
the length of a session, and hands its contents to the layer's owner.

An annotations document only fills gaps and appends, so there is no order of
precedence to define: the layer first, then the person's additions, marked as
theirs. Its `proposals` are never laid over anything.

THE MARKER CONTRACT. `compose` returns a view: a layer document in memory with
the annotations in place. It is never validated and never saved, because it
carries keys the layer schema does not have, all of them beginning `_private`:

- On a table, column or metric, `_private` maps a field's name to the part of
  that field which came from the annotations. The field itself holds the
  layer's content and the private content together, so a reader that knows
  nothing of the marker still works:

      table["knowledge"]["usage_notes"] == ["Loaded nightly.", "Closes on the 5th."]
      table["_private"] == {"usage_notes": ["Closes on the 5th."]}

  Fields are `description` and `ai_context` (strings), `synonyms` and
  `usage_notes` (lists of strings), `required_filters` (whole entries, always
  advisory) and `common_queries` (whole entries, never verified). An element
  is private when it is in the list `_private` holds for its field.
- On a table, `_private_hidden: True` when its reader asked not to be offered
  it. The table still answers when it is named.
- On an entry of `repo_knowledge.routing`, `_private: True` when the whole
  entry is private. Those come first. A layer's own `avoid` is untouched, and
  still wins.
- On `semantic_layer`, `_private` holds what happened: `base_missing` (rows
  whose object the layer no longer has), `demoted` (descriptions shown as
  `ai_context` because the layer now has its own) and `dropped` (notes over
  the per-table limit). All three are lists of strings and may be empty.

A layer without annotations has none of these keys.
"""

from __future__ import annotations

import copy
import hashlib
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from semlayer import env_file
from semlayer import knowledge as k
from semlayer.errors import SpecError

# ------------------------------------------------------------------ the file --


def default_path(base_name: str) -> Path:
    """Where the annotations for the layer called `base_name` are kept.

    A layer's name is free text and may hold a slash or `..`. One that is not
    a plain file name is written as one, with a digest so that two such names
    cannot share a file.
    """
    safe = re.sub(r"[^\w.-]+", "_", base_name).lstrip(".") or "layer"
    if safe != base_name:
        safe += "-" + hashlib.sha256(base_name.encode()).hexdigest()[:8]
    return env_file.home() / "annotations" / f"{safe}.yaml"


def new(base_doc: dict, by: str | None = None, signal: str = "human") -> dict:
    """An empty annotations document for this layer.

    The warehouse is copied exactly as the layer spells it: it is compared by
    equality, to tell apart two layers that share a name.
    """
    sl = base_doc["semantic_layer"]
    base = {"name": sl["name"]}
    if sl.get("warehouse"):
        base["warehouse"] = sl["warehouse"]
    body: dict[str, Any] = {"spec_version": k.SPEC_VERSION, "base": base}
    if by:
        body["author"] = {"by": by, "signal": signal}
    return {"semantic_annotations": body}


def load(path: str | Path) -> dict:
    """Read an annotations document. Raises when the file is anything else."""
    from semlayer.validate import _read_mapping

    doc, problem = _read_mapping(path)
    if problem:
        raise SpecError(f"cannot read annotations at {path}: {problem}")
    if not isinstance(doc.get("semantic_annotations"), dict):
        raise SpecError(f"not an annotations document: {path}",
                        hint="expected a top-level `semantic_annotations:` mapping")
    return doc


def save(path: str | Path, doc: dict) -> None:
    """Write an annotations document, creating its directory."""
    from semlayer.session import save_document

    save_document(path, doc)


def load_for(base_doc: dict, path: str | Path) -> dict:
    """Read the annotations at `path`, refusing any that are not valid or not for this layer."""
    from semlayer.validate import validate_annotations

    doc = load(path)
    errors = validate_annotations(doc, base_doc).errors
    if errors:
        raise SpecError(f"the annotations at {path} cannot be used with this layer: {errors[0]}",
                        hint="name another file with --private PATH, or correct this one")
    return doc


def open_for(base_doc: dict, path: str | Path, by: str | None = None,
             signal: str = "human") -> dict:
    """The annotations at `path`, or a new document when there is no file yet."""
    return load_for(base_doc, path) if Path(path).exists() else new(base_doc, by, signal)


def _body(doc: dict) -> dict:
    return doc["semantic_annotations"]


_LISTS = ("synonyms", "usage_notes", "advisory_filters", "common_queries")


def _size(row: dict) -> int:
    return (sum(len(row.get(key) or []) for key in _LISTS)
            + sum(1 for key in ("description", "ai_context", "hidden") if row.get(key))
            + sum(_size(c) for c in row.get("columns") or []))


def rows(overlay_doc: dict) -> int:
    """How many things the annotations say, proposals not counted."""
    sa = _body(overlay_doc)
    return (sum(_size(r) for r in [*(sa.get("tables") or []), *(sa.get("metrics") or [])])
            + len(sa.get("routing") or []))


# ----------------------------------------------------------------- composing --

def _by_name(objs: list[dict] | None, hub: str | None) -> Callable[[str], dict | None]:
    """Look up by name. A hub's own objects may be named bare, as its file names them.

    An orphaned object is not found: the layer keeps it as a record of what
    the warehouse no longer has, and a note on it would never be read.
    """
    index = {o["name"]: o for o in objs or [] if o.get("lifecycle") != "orphaned"}
    return lambda ref: index.get(ref) or (index.get(f"{hub}/{ref}") if hub else None)


def _hub_name(sl: dict) -> str | None:
    return sl["name"] if sl.get("members") else None


def _mark(obj: dict, key: str, private: Any) -> None:
    obj.setdefault("_private", {})[key] = private


def _add_prose(obj: dict, row: dict, where: str, told: dict[str, list[str]]) -> None:
    """Description, `ai_context` and synonyms, onto a table, a column or a metric."""
    said = [row["ai_context"]] if row.get("ai_context") else []
    text = row.get("description")
    if text and not obj.get("description"):
        obj["description"] = text
        _mark(obj, "description", text)
    elif text and text != obj["description"]:
        said.append(text)
        told["demoted"].append(where)
    said = [s for s in said if s not in (obj.get("ai_context") or "")]
    if said:
        note = "\n".join(said)
        obj["ai_context"] = f"{obj['ai_context']}\n{note}" if obj.get("ai_context") else note
        _mark(obj, "ai_context", note)
    held = {s.casefold() for s in obj.get("synonyms") or []}
    fresh = [s for s in row.get("synonyms") or [] if s.casefold() not in held]
    if fresh:
        obj["synonyms"] = [*(obj.get("synonyms") or []), *fresh]
        _mark(obj, "synonyms", fresh)


def _add_notes(kn: dict, row: dict, where: str, told: dict[str, list[str]]) -> list[str]:
    fresh: list[str] = []
    for text in row.get("usage_notes") or []:
        cut, status = k.fit_note(text, [*(kn.get("usage_notes") or []), *fresh])
        if status in ("written", "truncated"):
            fresh.append(cut)
        elif status == "full":
            told["dropped"].append(f"{where}: {cut}")
    return fresh


def _add_knowledge(t: dict, row: dict, told: dict[str, list[str]]) -> None:
    kn = dict(t.get("knowledge") or {})
    filters = [f["expr"] for f in kn.get("required_filters") or []]
    asked = {q["question"].casefold() for q in kn.get("common_queries") or []}
    added: dict[str, list] = {
        "usage_notes": _add_notes(kn, row, t["name"], told),
        "required_filters": [
            {"expr": f["expr"], "enforcement": "advisory", "scope": "all",
             **({"reason": f["reason"]} if f.get("reason") else {})}
            for f in row.get("advisory_filters") or [] if f["expr"] not in filters],
        "common_queries": [{**q, "verified": False, "source": "human"}
                           for q in row.get("common_queries") or []
                           if q["question"].casefold() not in asked]}
    for key, fresh in added.items():
        if fresh:
            kn[key] = [*(kn.get(key) or []), *fresh]
            _mark(t, key, fresh)
    if any(added.values()):
        t["knowledge"] = kn


def _add_table(t: dict, row: dict, told: dict[str, list[str]]) -> None:
    _add_prose(t, row, t["name"], told)
    _add_knowledge(t, row, told)
    if row.get("hidden"):
        t["_private_hidden"] = True
    columns = _by_name(t.get("columns"), None)
    for r in row.get("columns") or []:
        where = f"{t['name']}.{r['ref']}"
        c = columns(r["ref"])
        if c is None:
            told["base_missing"].append(where)
        else:
            _add_prose(c, r, where, told)


def _add_routing(sl: dict, sa: dict, told: dict[str, list[str]]) -> None:
    table = _by_name(sl.get("tables"), _hub_name(sl))
    private = []
    for r in sa.get("routing") or []:
        found = [t["name"] for ref in r["use"] if (t := table(ref))]
        told["base_missing"] += [ref for ref in r["use"] if not table(ref)]
        known = k._shared_route({"semantic_layer": sl}, r["intent"]).get("use") or []
        if set(found) - set(known):
            private.append({"intent": r["intent"], "use": found, "_private": True})
    if private:
        rk = dict(sl.get("repo_knowledge") or {})
        sl["repo_knowledge"] = {**rk, "routing": [*private, *(rk.get("routing") or [])]}


def _open_copy(sl: dict, sa: dict) -> dict:
    """The layer's body with every object the annotations touch copied.

    The rest is shared with the original, which nothing here writes to: a
    layer of two thousand tables is not copied to add one note.
    """
    out = dict(sl)
    for key in ("tables", "metrics"):
        lookup = _by_name(sl.get(key), _hub_name(sl))
        touched = {id(o) for r in sa.get(key) or [] if (o := lookup(r["ref"]))}
        if sl.get(key):
            out[key] = [copy.deepcopy(o) if id(o) in touched else o for o in sl[key]]
    return out


def compose(base_doc: dict, overlay_doc: dict) -> tuple[dict, list[str]]:
    """The layer with the annotations laid over it, and the refs the layer does not have.

    `base_doc` is not changed. Read the result and discard it: the module
    docstring says how private content is marked, and why it is never saved. A row the layer
    already says, as it does once the annotations are promoted, adds nothing.
    """
    sa = _body(overlay_doc)
    sl = _open_copy(base_doc["semantic_layer"], sa)
    told: dict[str, list[str]] = {"base_missing": [], "demoted": [], "dropped": []}
    table, metric = (_by_name(sl.get(key), _hub_name(sl)) for key in ("tables", "metrics"))
    for row in sa.get("tables") or []:
        t = table(row["ref"])
        if t is None:
            told["base_missing"].append(row["ref"])
        else:
            _add_table(t, row, told)
    for row in sa.get("metrics") or []:
        m = metric(row["ref"])
        if m is None:
            told["base_missing"].append(f"metrics/{row['ref']}")
        else:
            _add_prose(m, row, f"metrics/{m['name']}", told)
    _add_routing(sl, sa, told)
    told["base_missing"] = list(dict.fromkeys(told["base_missing"]))
    sl["_private"] = told
    return {**base_doc, "semantic_layer": sl}, told["base_missing"]


# ----------------------------------------------------------------- proposals --

def pending(overlay_doc: dict | None, base_doc: dict, table: str | None = None) -> list[dict]:
    """Proposals nobody has ruled on, from both documents, optionally those about one table.

    Each is a copy with `held_in` added: `layer` or `annotations`. One that
    has reached the layer is the layer's, so a claim ruled on there is no
    longer pending here, whatever the annotations still say.
    """
    shared = base_doc["semantic_layer"].get("proposals") or []
    known = {p["id"] for p in shared}
    own = (_body(overlay_doc).get("proposals") or []) if overlay_doc else []
    out = [{**p, "held_in": "layer"} for p in shared]
    out += [{**p, "held_in": "annotations"} for p in own if p["id"] not in known]
    out = [p for p in out if p["status"] == "pending"]
    if table is None:
        return out
    t = k.find_table(base_doc, table)
    name = t["name"] if t else table
    return [p for p in out if name in k.tables_of(base_doc, p)]


def decided(overlay_doc: dict, base_doc: dict) -> list[dict]:
    """The author's proposals the layer's reviewers have ruled on, as the layer records them."""
    own = {p["id"] for p in _body(overlay_doc).get("proposals") or []}
    return [p for p in base_doc["semantic_layer"].get("proposals") or []
            if p["id"] in own and p["status"] != "pending"]


# ----------------------------------------------------------------- promotion --

@dataclass
class PromoteReport:
    """What promotion put into the layer, and what it left behind and why."""

    written: list[dict[str, str]] = field(default_factory=list)            # where, field
    proposals_added: list[dict[str, str]] = field(default_factory=list)    # id, kind, target
    proposals_known: list[dict[str, str]] = field(default_factory=list)    # and status
    already: list[dict[str, str]] = field(default_factory=list)
    base_missing: list[str] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)            # where, reason

    @property
    def changed(self) -> bool:
        """Whether the layer in memory differs from the one that was read."""
        return bool(self.written or self.proposals_added)

    def as_dict(self) -> dict[str, Any]:
        """The report for `--json`."""
        return {"changed": self.changed, **asdict(self)}


class _Promotion:
    """One promotion in progress: the layer, who wrote the rows, and the report."""

    def __init__(self, base: dict, overlay_doc: dict, by: str | None) -> None:
        author = _body(overlay_doc).get("author") or {}
        self.who = k.Signer(author.get("by") or by, author.get("signal") or "human")
        self.base = base
        self.report = PromoteReport()

    def tell(self, where: str, wrote: str, result: dict[str, Any]) -> None:
        """File one statement's result under the heading it belongs to."""
        r = self.report
        if result["cell"] == "refused":
            r.skipped.append({"where": where, "reason": str(result["reason"])})
        elif result.get("proposals") and not result["written"]:
            pid = result["proposals"][0]
            twin = next(p for p in self.base["semantic_layer"]["proposals"] if p["id"] == pid)
            r.proposals_known.append({"id": pid, "kind": wrote, "target": where,
                                      "status": twin["status"]})
        elif not result["written"]:
            r.already.append({"where": where, "field": wrote})
        elif result["cell"] == "proposal":
            r.proposals_added.append({"id": result["proposals"][0], "kind": wrote,
                                      "target": where})
        else:
            r.written.append({"where": where, "field": wrote})

    def prose(self, obj: dict, row: dict, where: str) -> None:
        """A row's description, `ai_context` and synonyms."""
        if row.get("description"):
            # the layer may have gained a description of its own since. Two
            # descriptions of one object is a question for its reviewers.
            tg = k.Target.layer(self.base, suggest=True)
            self.tell(where, "description", k.describe(tg, where, row["description"], self.who))
        if row.get("ai_context"):
            self._context(obj, row["ai_context"], where)
        if row.get("synonyms"):
            self.tell(where, "synonyms", k.synonym(self.base, where, row["synonyms"], self.who))

    def _context(self, obj: dict, text: str, where: str) -> None:
        held = obj.get("ai_context") or ""
        if text in held:
            self.report.already.append({"where": where, "field": "ai_context"})
            return
        obj["ai_context"] = f"{held}\n{text}" if held else text
        k._sign(obj, "added to ai_context", self.who, "ai_context")
        self.report.written.append({"where": where, "field": "ai_context"})

    def table(self, t: dict, row: dict) -> None:
        """Everything a table's row says, its columns included."""
        name = t["name"]
        self.prose(t, row, name)
        for text in row.get("usage_notes") or []:
            self.tell(name, "usage_notes", k.note(self.base, name, text, self.who))
        for f in row.get("advisory_filters") or []:
            self.tell(name, "required_filters",
                      k.filter_rule(self.base, name, f["expr"], f.get("reason") or "",
                                    by=self.who))
        for q in row.get("common_queries") or []:
            self._query(t, q)
        if row.get("hidden"):
            self.report.skipped.append(
                {"where": name, "reason": "hidden applies to its reader only"})
        columns = _by_name(t.get("columns"), None)
        for r in row.get("columns") or []:
            c, where = columns(r["ref"]), f"{name}.{r['ref']}"
            if c is None:
                self.report.base_missing.append(where)
            else:
                self.prose(c, r, where)

    def _query(self, t: dict, q: dict) -> None:
        """A saved query, unverified: promoting a file is not reading the SQL in it."""
        kn = t.get("knowledge") or {}
        held = kn.get("common_queries") or []
        if any(h["question"].casefold() == q["question"].casefold() for h in held):
            self.report.already.append({"where": t["name"], "field": "common_queries"})
            return
        entry = {**q, "verified": False, "source": "human", "lifecycle": "inferred"}
        k._sign(entry, "added to common_queries", self.who)
        t["knowledge"] = {**kn, "common_queries": [*held, entry]}
        k._sign(t, "added to common_queries", self.who, "common_queries")
        self.report.written.append({"where": t["name"], "field": "common_queries"})

    def route(self, row: dict) -> None:
        """The tables to use for an intent, added behind the ones the layer names."""
        intent, where = row["intent"], f"routing: {row['intent']}"
        entry = k._shared_route(self.base, intent)
        avoided = {a["table"] for a in entry.get("avoid") or []}
        fresh = []
        for ref in row["use"]:
            t = k.find_table(self.base, ref)
            if t is None:
                self.report.base_missing.append(ref)
            elif t["name"] in avoided:
                self.report.skipped.append(
                    {"where": where, "reason": f"the layer says to avoid {t['name']} for this"})
            elif t["name"] not in (entry.get("use") or []):
                why = k._route_problem(self.base, t["name"], None)
                if why:
                    self.report.skipped.append({"where": where, "reason": why})
                else:
                    fresh.append(t["name"])
        if not fresh:
            return
        if not entry:
            entry = {"intent": intent}
            k._routing(k.Target.layer(self.base)).append(entry)
        entry["use"] = [*(entry.get("use") or []), *fresh]
        k._sign(entry, f"added to use: {', '.join(fresh)}", self.who, "use")
        self.report.written.append({"where": where, "field": "use"})

    def proposal(self, p: dict) -> None:
        """One proposal, still pending, unless the layer has seen the claim before."""
        sl, r = self.base["semantic_layer"], self.report
        line = {"id": p["id"], "kind": p["kind"], "target": p["target"]}
        twin = next((x for x in sl.get("proposals") or [] if x["id"] == p["id"]), None)
        if twin:
            r.proposals_known.append({**line, "status": twin["status"]})
        elif p["status"] != "pending":
            r.skipped.append({"where": p["target"],
                              "reason": f"proposal {p['id']} is already {p['status']}"})
        else:
            missing, why = _unresolved(self.base, p)
            if missing:
                r.base_missing.append(p["target"])
            elif why:
                r.skipped.append({"where": p["target"], "reason": why})
            else:
                sl.setdefault("proposals", []).append(copy.deepcopy(p))
                r.proposals_added.append(line)


def _unresolved(base: dict, p: dict) -> tuple[bool, str | None]:
    """Whether a proposal names something the layer lacks, or why else it cannot go in."""
    from semlayer.validate import ValidationResult, _check_proposal_refs, _index, present

    result = ValidationResult()
    _check_proposal_refs(_index(present(base["semantic_layer"]), result), [p], in_layer=False)
    missing = any(w.startswith("base_missing") for w in result.warnings)
    others = [*result.errors, *(w for w in result.warnings if not w.startswith("base_missing"))]
    return missing, others[0] if others else None


def promote(base_doc: dict, overlay_doc: dict, by: str | None = None) -> PromoteReport:
    """Write the annotations into the layer in memory, and say what happened to each row.

    Notes, names and advisory filters go onto the objects they annotate, signed
    by the annotations' author (`by` stands in when the file names none).
    Proposals join the layer's own, still pending. Nothing is reviewed here
    and the annotations are not changed, so running it again adds only what is
    new since.
    """
    from semlayer.validate import validate_annotations

    if base_doc["semantic_layer"].get("members"):
        raise SpecError("cannot promote into a hub: its tables belong to its member files",
                        hint="attach the annotations to one member, and promote into that file")
    errors = validate_annotations(overlay_doc, base_doc).errors
    if errors:
        raise SpecError(f"these annotations cannot be promoted into this layer: {errors[0]}")
    sl, sa = base_doc["semantic_layer"], _body(overlay_doc)
    run = _Promotion(base_doc, overlay_doc, by)
    tables = _by_name(sl.get("tables"), None)
    for row in sa.get("tables") or []:
        t = tables(row["ref"])
        if t is None:
            run.report.base_missing.append(row["ref"])
        else:
            run.table(t, row)
    metrics = _by_name(sl.get("metrics"), None)
    for row in sa.get("metrics") or []:
        m = metrics(row["ref"])
        if m is None:
            run.report.base_missing.append(f"metrics/{row['ref']}")
        else:
            run.prose(m, row, f"metrics/{m['name']}")
    for row in sa.get("routing") or []:
        run.route(row)
    for p in sa.get("proposals") or []:
        run.proposal(p)
    run.report.base_missing = list(dict.fromkeys(run.report.base_missing))
    if run.report.changed:
        k.stamp_version(base_doc)
    return run.report


def _counted(entries: list[dict[str, str]]) -> list[str]:
    """`where: field`, once each, with a count when there are several."""
    lines = [f"{e['where']}: {e['field']}" for e in entries]
    return [f"{x} ({n})" if (n := lines.count(x)) > 1 else x for x in dict.fromkeys(lines)]


def render_report(r: PromoteReport) -> str:
    """The changeset the layer's owner reads before opening the diff."""
    out = ["# Promote report" if r.changed else "promote: nothing new to write"]
    for label, items in (
            ("Annotations written", _counted(r.written)),
            ("Proposals added (pending; answer them with `semlayer review`)",
             [f"{p['id']} {p['kind']} on {p['target']}" for p in r.proposals_added]),
            ("Proposals the layer already has",
             [f"{p['id']} {p['kind']} on {p['target']}: {p['status']}"
              for p in r.proposals_known]),
            ("Already in the layer", _counted(r.already)),
            ("base_missing (the layer no longer has these; rows kept in the annotations)",
             r.base_missing),
            ("Not promoted", [f"{s['where']}: {s['reason']}" for s in r.skipped])):
        if items:
            out.append(f"\n## {label}")
            out += [f"- {x}" for x in items]
    return "\n".join(out)
