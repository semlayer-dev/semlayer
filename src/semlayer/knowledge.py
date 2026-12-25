# SPDX-License-Identifier: FSL-1.1-ALv2
"""Statements about a layer, written into it by the person who owns it.

`review` answers questions the engine asked. This module is for what nobody
asked: the filter every finance query needs, the table that was replaced, the
join no naming rule could find. Each kind of statement is one function that
takes the document, checks what it was told against that document, and either
writes it or says why not. A layer is read by compilers and agents that act on
it, so a statement that names a column that does not exist, or a filter that
is not a condition, is refused here rather than discovered in somebody's SQL.

The person may not own the layer. Their statements go to a private annotations
document instead (`overlay`), checked against the layer in exactly the same
way. `Target` says which of the two a statement is for, and every function
takes one; a bare layer document means "write it into this layer".

Every function returns the same dict: `written`, `kind`, `cell`, `where`,
`reason`, `document`, and `proposals` (ids) when there are any. The cell says
what the write means:

- `applied`: prose and names. Nothing compiles from it, so the object keeps
  whatever lifecycle it had. In an annotations document it takes effect for
  its author alone.
- `reviewed`: a claim something acts on. The object is marked `reviewed`, the
  same standing a review verdict gives it, and re-inference keeps it.
- `proposal`: the same claim from someone who does not own the layer. It is
  recorded for the layer's reviewers and applied to nobody's view, its
  author's included: one person's private filter would give that person
  numbers the rest of the team does not have.
- `refused`: nothing was written, and `reason` says what would be accepted.

`state` runs any statement by name. Accepting a proposal in review goes
through it too, so a claim is checked and written by the same code whoever
made it. The functions mutate documents in memory and never touch a file or
print.
"""

from __future__ import annotations

import copy
import datetime as _dt
import difflib
import functools
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Concatenate, ParamSpec, cast

import sqlglot
from sqlglot import exp

NOTES_PER_TABLE = 10
# Where the rendered context cuts a note. A longer one would read whole in
# `table_detail` and lose its end in the context an agent answers from.
NOTE_CHARS = 220
SPEC_VERSION = "0.7.0"          # the first version with proposals and provenance.field

_GONE = ("deprecated", "orphaned")
_SETTLED = ("reviewed", "certified")


# ------------------------------------------------------- who, and into what --

@dataclass(frozen=True)
class Signer:
    """Who a statement is signed as. `source` leads the provenance line when it has one."""

    by: str | None = None
    signal: str = "human"
    source: str | None = None


def _signer(by: str | Signer | None) -> Signer:
    return by if isinstance(by, Signer) else Signer(by)


@dataclass
class Target:
    """The layer a statement is checked against, and the document it is written into.

    `annotations` is the private document, or None when the layer itself is
    written. `suggest` writes contested claims to the layer as proposals: for
    claims a document made, which nobody has yet agreed to.
    """

    doc: dict
    path: str | None = None
    annotations: dict | None = None
    suggest: bool = False
    evidence: list[str] = field(default_factory=list)

    @classmethod
    def layer(cls, doc: dict, path: str | None = None, *, suggest: bool = False) -> Target:
        """Write into the layer `doc`, which was read from `path`."""
        return cls(doc, path, suggest=suggest)

    @classmethod
    def overlay(cls, annotations: dict, path: str | None, base: dict) -> Target:
        """Write into `annotations`; `base` is only read."""
        return cls(base, path, annotations)

    @property
    def proposes(self) -> bool:
        """Whether a contested claim is recorded for review rather than written."""
        return self.annotations is not None or self.suggest

    @property
    def body(self) -> dict:
        """The part of the written document that holds its lists."""
        return (self.doc["semantic_layer"] if self.annotations is None
                else self.annotations["semantic_annotations"])

    def row(self, table: str, column: str | None = None) -> dict:
        """The annotations row for a table or column, added if there is none yet."""
        r = _row(self.body, "tables", table)
        return r if column is None else _row(r, "columns", column)

    def held(self, table: str, column: str | None = None) -> dict:
        """The annotations row if there is one, else an empty dict. Adds nothing."""
        if self.annotations is None:
            return {}
        r = _held(self.body, "tables", table)
        return r if column is None else _held(r, "columns", column)


def _held(parent: dict, key: str, ref: str) -> dict:
    return next((r for r in parent.get(key) or [] if r["ref"] == ref), {})


def _row(parent: dict, key: str, ref: str) -> dict:
    found = _held(parent, key, ref)
    if not found:
        found = {"ref": ref}
        parent.setdefault(key, []).append(found)
    return found


_P = ParamSpec("_P")
_Result = dict[str, Any]


def _statement(fn: Callable[Concatenate[Target, _P], _Result],
               ) -> Callable[Concatenate[dict | Target, _P], _Result]:
    """Let a statement take a bare layer document, and say in its result which file it wrote."""
    @functools.wraps(fn)
    def run(doc: dict | Target, *args: _P.args, **kwargs: _P.kwargs) -> _Result:
        tg = doc if isinstance(doc, Target) else Target.layer(doc)
        out = fn(tg, *args, **kwargs)
        if out["written"] and tg.annotations is None:
            stamp_version(tg.doc)
        return {**out, "document": tg.path if out["written"] else None}
    return run


def stamp_version(doc: dict) -> None:
    """Raise a layer's `spec_version` to the one that has the fields written here."""
    sl = doc["semantic_layer"]
    parts = str(sl.get("spec_version", "")).split(".")
    if all(p.isdigit() for p in parts) and [int(p) for p in parts] < [0, 7, 0]:
        sl["spec_version"] = SPEC_VERSION


# ------------------------------------------------------------------ results --

def _result(kind: str, cell: str, where: str, *, written: bool = True,
            reason: str | None = None) -> dict[str, Any]:
    return {"written": written, "kind": kind, "cell": cell, "where": where, "reason": reason}


def refused(kind: str, where: str, reason: str) -> dict[str, Any]:
    """The answer for a statement that was not written, and why."""
    return {**_result(kind, "refused", where, written=False, reason=reason), "document": None}


def _already(kind: str, cell: str, where: str) -> dict[str, Any]:
    return _result(kind, cell, where, written=False, reason="already recorded")


# ---------------------------------------------------------------- proposals --

def _ruling(p: dict) -> str:
    if p["status"] == "pending":
        return "already proposed, and waiting for review"
    who = f" by {p['decided_by']}" if p.get("decided_by") else ""
    when = f" on {p['decided']}" if p.get("decided") else ""
    note = f": {p['note']}" if p.get("note") else ""
    return f"this was already proposed, and {p['status']}{who}{when}{note}"


def _propose(tg: Target, kind: str, claim: tuple[str, str, dict], reason: str,
             checks: tuple[str, ...], by: str | Signer | None) -> dict[str, Any]:
    """Record a contested claim as `claim` = (proposal kind, target, value).

    Its id is derived from the claim, so one that was made before, by anyone
    and with whatever reason, is recognised here instead of queued again.
    """
    from semlayer.validate import proposal_id

    proposal_kind, where, value = claim
    pid = proposal_id(proposal_kind, where, value)
    known = [*(tg.doc["semantic_layer"].get("proposals") or []), *(tg.body.get("proposals") or [])]
    twin = next((p for p in known if p["id"] == pid), None)
    if twin:
        out = _result(kind, "proposal", where, written=False, reason=_ruling(twin))
        return {**out, "proposals": [pid]}
    who = _signer(by)
    entry: dict[str, Any] = {"id": pid, "kind": proposal_kind, "target": where, "value": value}
    if _clean(reason):
        entry["reason"] = _clean(reason)
    if tg.evidence:
        entry["evidence"] = list(tg.evidence)
    entry.update({"by": who.by or "unknown", "signal": who.signal,
                  "date": _dt.date.today().isoformat(),
                  "checks": [{"check": c, "result": "ok"} for c in checks],
                  "status": "pending", "decided_by": None, "decided": None})
    tg.body.setdefault("proposals", []).append(entry)
    return {**_result(kind, "proposal", where), "proposals": [pid]}


# ------------------------------------------------------------- shared pieces --

def _sign(obj: dict, detail: str, by: str | Signer | None, wrote: str | None = None) -> None:
    # `set: ` is the prefix `review.decisions` reads back as a verdict. Details
    # without it must not quote the user's text: the reader falls back to
    # looking for the words "accept" and "reject" in it.
    who = _signer(by)
    entry = {"signal": who.signal, "date": _dt.date.today().isoformat()}
    if who.by:
        entry["by"] = who.by
    if wrote:
        entry["field"] = wrote
    entry["detail"] = f"{who.source}: {detail.removeprefix('set: ')}" if who.source else detail
    obj.setdefault("provenance", []).append(entry)


def _mark_reviewed(obj: dict) -> None:
    """Raise an object to `reviewed`; a certified one already stands higher."""
    if obj.get("lifecycle") != "certified":
        obj["lifecycle"] = "reviewed"


def _clean(text: str) -> str:
    return " ".join(str(text).split())


def _named(objs: list[dict], name: str) -> dict | None:
    """The object called `name`, exactly, or else the only one that differs by case."""
    for o in objs:
        if o["name"] == name:
            return o
    near = [o for o in objs if o["name"].casefold() == name.casefold()]
    return near[0] if len(near) == 1 else None


def find_table(doc: dict, name: str) -> dict | None:
    """The table called `name` in this document."""
    return _named(doc["semantic_layer"].get("tables") or [], name)


def find_column(doc: dict, ref: str) -> tuple[dict, dict] | None:
    """The table and column `ref` names. Table names may themselves hold dots."""
    for i in (i for i, ch in enumerate(ref) if ch == "."):
        t = find_table(doc, ref[:i])
        c = _named(t["columns"], ref[i + 1:]) if t else None
        if t and c:
            return t, c
    return None


def _find_metric(doc: dict, ref: str) -> dict | None:
    return _named(doc["semantic_layer"].get("metrics") or [], ref.removeprefix("metrics/"))


def _find_object(doc: dict, ref: str) -> tuple[dict, str] | None:
    """A table, a column or `metrics/NAME`, with its canonical reference."""
    t = find_table(doc, ref)
    if t:
        return t, t["name"]
    hit = find_column(doc, ref)
    if hit:
        return hit[1], f"{hit[0]['name']}.{hit[1]['name']}"
    m = _find_metric(doc, ref) if ref.startswith("metrics/") else None
    return (m, f"metrics/{m['name']}") if m else None


def _split(doc: dict, where: str) -> tuple[str, str | None]:
    """The table and column names behind a canonical reference."""
    hit = None if find_table(doc, where) else find_column(doc, where)
    return (hit[0]["name"], hit[1]["name"]) if hit else (where, None)


def tables_of(doc: dict, proposal: dict) -> list[str]:
    """The tables a proposal is about: its target's, or those a metric reads."""
    if proposal["kind"] == "metric":
        refs = [proposal["value"].get(k) for k in ("measure", "numerator", "denominator")]
    else:
        ref = proposal["target"]
        hit = _find_metric(doc, ref) if ref.startswith("metrics/") else None
        refs = [hit.get(k) for k in ("measure", "numerator", "denominator")] if hit else [ref]
    found = []
    for ref in refs:
        t = find_table(doc, str(ref)) or next(iter(find_column(doc, str(ref)) or ()), None)
        if t:
            found.append(t["name"])
    return list(dict.fromkeys(found))


def _unknown(doc: dict, ref: str) -> str:
    """Why `ref` was not found, with the nearest names that do exist."""
    tables = doc["semantic_layer"].get("tables") or []
    names = [t["name"] for t in tables]
    owner = next((t for t in sorted(tables, key=lambda t: -len(t["name"]))
                  if ref.casefold().startswith(t["name"].casefold() + ".")), None)
    if owner:
        names = [f"{owner['name']}.{c['name']}" for c in owner["columns"]]
    elif ref.startswith("metrics/"):
        names = [f"metrics/{m['name']}" for m in doc["semantic_layer"].get("metrics") or []]
    if not owner and _wrong_scope(doc, ref):
        return _wrong_scope(doc, ref)
    near = difflib.get_close_matches(ref, names, n=3)
    tail = f"; did you mean {', '.join(near)}?" if near else ""
    return f"{ref!r} is not in this document{tail}"


def _wrong_scope(doc: dict, ref: str) -> str:
    """What to say when a reference is written for a hub and this is a member, or the reverse."""
    hub, qualified = bool(doc["semantic_layer"].get("members")), "/" in ref
    if hub == qualified or ref.startswith("metrics/"):
        return ""
    if hub:
        return (f"{ref!r}: this layer is a hub, so its tables are named member/table. "
                "Annotations attach to one member or to the hub, not both")
    return (f"{ref!r}: this layer is not a hub, so its tables are named without a member. "
            "Annotations attach to one member or to the hub, not both")


def _gone(obj: dict, where: str) -> str | None:
    """Why a claim cannot be put on an object that is deprecated or orphaned.

    Marking it `reviewed` would quietly bring it back into use.
    """
    if obj.get("lifecycle") in _GONE:
        return (f"{where} is {obj['lifecycle']}; writing this would mark it reviewed and "
                "put it back into use")
    return None


def document_dialect(doc: dict) -> str:
    """The SQL dialect of the warehouse this document describes (DuckDB when unrecorded)."""
    from semlayer.agent_query import dialect_for
    from semlayer.session import family

    return dialect_for(family(doc["semantic_layer"].get("warehouse") or ""))


def _render(node: exp.Expression, dialect: str) -> str:
    return node.sql(dialect=dialect, comments=False,
                    unsupported_level=sqlglot.ErrorLevel.IGNORE)


def dialect_text(expr: str | dict | None, dialect: str) -> str:
    """The SQL of a `dialect_sql` field for one dialect; a map without it gives its first."""
    if isinstance(expr, dict):
        return expr.get(dialect) or next(iter(expr.values()), "")
    return str(expr or "")


def _dialect_sql(text: str, dialect: str) -> str | dict[str, str]:
    """`text` as the format stores it: plain unless only this dialect reads it that way."""
    try:
        plain = cast(exp.Expression, sqlglot.parse_one(text, read="duckdb"))
        tagged = cast(exp.Expression, sqlglot.parse_one(text, read=dialect))
        same = (_render(plain, "duckdb") == _render(tagged, "duckdb")
                == _render(tagged, dialect))
    except sqlglot.errors.SqlglotError:
        same = False
    return text if same or dialect == "duckdb" else {dialect: text}


# --------------------------------------------------------- prose and synonyms --

def fit_note(text: str, held: list[str]) -> tuple[str, str]:
    """`text` as it would be stored beside `held`, and how it fits.

    The second value is `written`, `truncated`, `duplicate`, `full` or `empty`.
    The caps exist because every note on a table is put in front of an agent
    each time that table comes up.
    """
    text = _clean(text)
    if not text:
        return text, "empty"
    cut = text[:NOTE_CHARS - 1].rstrip() + "…" if len(text) > NOTE_CHARS else text
    if cut.casefold() in {n.casefold() for n in held}:
        return cut, "duplicate"
    if len(held) >= NOTES_PER_TABLE:
        return cut, "full"
    return cut, "truncated" if cut != text else "written"


def _notes(t: dict) -> list[str]:
    return (t.get("knowledge") or {}).get("usage_notes") or []


def add_usage_note(table: dict, text: str) -> str:
    """Append one usage note to a layer's table within the caps; returns how it fitted."""
    cut, status = fit_note(text, _notes(table))
    if status in ("written", "truncated"):
        table["knowledge"] = {**(table.get("knowledge") or {}),
                              "usage_notes": [*_notes(table), cut]}
    return status


@_statement
def note(tg: Target, table: str, text: str, by: str | Signer | None = None) -> dict[str, Any]:
    """Add a usage note to a table."""
    t = find_table(tg.doc, table)
    if t is None:
        return refused("note", table, _unknown(tg.doc, table))
    where = t["name"]
    # the layer's own notes count towards the limit: both are read together
    private = tg.held(where).get("usage_notes") or []
    cut, status = fit_note(text, [*_notes(t), *private])
    if status == "empty":
        return refused("note", where, "the note is empty")
    if status == "full":
        return refused("note", where, f"it already has {NOTES_PER_TABLE} usage notes, which is "
                                      "the limit; remove one in the file first")
    if status == "duplicate":
        return _already("note", "applied", where)
    if tg.annotations is None:
        add_usage_note(t, text)
        _sign(t, "added to usage_notes", by, "usage_notes")
    else:
        tg.row(where)["usage_notes"] = [*private, cut]
    reason = f"truncated to {NOTE_CHARS} characters" if status == "truncated" else None
    return _result("note", "applied", where, reason=reason)


@_statement
def describe(tg: Target, target: str, text: str,
             by: str | Signer | None = None, reason: str = "") -> dict[str, Any]:
    """Describe a table, column or metric; replacing a description is a contested change."""
    text = _clean(text)
    hit = _find_object(tg.doc, target)
    if hit is None:
        return refused("describe", target, _unknown(tg.doc, target))
    obj, where = hit
    old = obj.get("description")
    if text and old == text:
        return _already("describe", "applied", where)
    # an annotations document describes tables and columns only
    if text and not old and (tg.annotations is None or not where.startswith("metrics/")):
        return _first_description(tg, obj, where, text, by)
    why = _gone(obj, where) if text else "the description is empty"
    if why:
        return refused("describe", where, why)
    if tg.proposes:
        return _propose(tg, "describe", ("description", where, {"text": text}), reason,
                        ("target_resolves",), by)
    obj["description"] = text
    _mark_reviewed(obj)
    _sign(obj, f"set: description, replacing: {old}", by, "description")
    return _result("describe", "reviewed", where)


def _first_description(tg: Target, obj: dict, where: str, text: str,
                       by: str | Signer | None) -> dict[str, Any]:
    """Describe what the layer leaves undescribed, which contradicts nobody."""
    if tg.annotations is None:
        obj["description"] = text
        _sign(obj, "added to description", by, "description")
        return _result("describe", "applied", where)
    names = _split(tg.doc, where)
    if tg.held(*names).get("description") == text:
        return _already("describe", "applied", where)
    tg.row(*names)["description"] = text
    return _result("describe", "applied", where)


@_statement
def synonym(tg: Target, target: str, aliases: str | list[str],
            by: str | Signer | None = None) -> dict[str, Any]:
    """Add other names (a list, or comma-separated) for a table, a column or `metrics/NAME`."""
    hit = _find_object(tg.doc, target)
    if hit is None:
        return refused("synonym", target, _unknown(tg.doc, target))
    obj, where = hit
    given = aliases.split(",") if isinstance(aliases, str) else aliases
    wanted = [a for a in (_clean(x) for x in given) if a]
    if not wanted:
        return refused("synonym", where, "no alias was given")
    metric = where.startswith("metrics/")
    names = _split(tg.doc, where)
    private = (tg.held(*names) if not metric
               else _held(tg.body, "metrics", obj["name"]) if tg.annotations is not None else {})
    have = {n.casefold() for n in (obj["name"], *(obj.get("synonyms") or []),
                                   *(private.get("synonyms") or []))}
    new = []
    for a in wanted:
        if a.casefold() not in have:
            have.add(a.casefold())
            new.append(a)
    if not new:
        return _already("synonym", "applied", where)
    if tg.annotations is None:
        obj["synonyms"] = [*(obj.get("synonyms") or []), *new]
        _sign(obj, "added to synonyms", by, "synonyms")
    else:
        row = _row(tg.body, "metrics", obj["name"]) if metric else tg.row(*names)
        row["synonyms"] = [*(row.get("synonyms") or []), *new]
    return _result("synonym", "applied", where)


@_statement
def hide(tg: Target, table: str) -> dict[str, Any]:
    """Leave a table out of listings and search for the author of the annotations."""
    t = find_table(tg.doc, table)
    if t is None:
        return refused("hide", table, _unknown(tg.doc, table))
    if tg.annotations is None:
        return refused("hide", t["name"], "hiding is private to one reader; to take a table out "
                                          "of use for everyone, deprecate it")
    if tg.held(t["name"]).get("hidden"):
        return _already("hide", "applied", t["name"])
    tg.row(t["name"])["hidden"] = True
    return _result("hide", "applied", t["name"])


# ------------------------------------------------------------------- filters --

_FILTER_SHAPE = ("a filter is one true/false condition over the table's own columns, "
                 "e.g. status <> 'C'")


def _is_condition(node: exp.Expression | None, booleans: set[str]) -> bool:
    """Whether this expression is true or false for a row, all the way through AND/OR/NOT."""
    if isinstance(node, (exp.Paren, exp.Not)):
        return _is_condition(node.this, booleans)
    if isinstance(node, exp.Connector):
        return _is_condition(node.left, booleans) and _is_condition(node.right, booleans)
    if isinstance(node, (exp.Predicate, exp.Boolean)):
        return True
    if isinstance(node, exp.Column):
        return node.name.lower() in booleans
    if isinstance(node, (exp.Func, exp.Cast)):
        from sqlglot.optimizer.annotate_types import annotate_types
        return bool(annotate_types(node.copy()).is_type("boolean"))
    return False


def _parse_condition(expr: str, dialect: str) -> exp.Expression | str:
    """The parsed expression, or why it is not one."""
    from semlayer.errors import plain_sql_error

    try:
        parsed = [n for n in sqlglot.parse(expr, read=dialect) if n is not None]
    except sqlglot.errors.SqlglotError as e:
        return f"it does not parse as {dialect}: {plain_sql_error(e, 160)}; {_FILTER_SHAPE}"
    if len(parsed) != 1:
        return f"expected one expression, got {len(parsed)}; {_FILTER_SHAPE}"
    return parsed[0]  # type: ignore[return-value]


def _check_shape(node: exp.Expression, t: dict) -> str | None:
    """Everything wrong with a parsed filter except the columns it names."""
    if isinstance(node, (exp.Query, exp.DDL, exp.DML, exp.Command, exp.Set, exp.Drop)):
        return f"that is a statement, not a condition; {_FILTER_SHAPE}"
    if node.find(exp.Query, exp.Table):
        return f"a subquery reads another table; {_FILTER_SHAPE}"
    if node.find(exp.AggFunc, exp.Window):
        return f"an aggregate or window has no value for a single row; {_FILTER_SHAPE}"
    if node.find(exp.Placeholder, exp.Parameter):
        return f"a parameter has no value here; {_FILTER_SHAPE}"
    booleans = {c["name"].lower() for c in t["columns"]
                if str(c.get("sql_type", "")).lower().startswith("bool")}
    if not _is_condition(node, booleans):
        return f"that is a value, not a condition; {_FILTER_SHAPE}"
    return None


def _bind_columns(node: exp.Expression, t: dict) -> str | None:
    """Resolve every column to this table, dropping the table's own name as a qualifier."""
    cols = {c["name"].lower() for c in t["columns"]}
    source = str(t.get("source") or t["name"]).lower()
    own = {t["name"].lower(), source, source.rsplit(".", 1)[-1]}
    refs = list(node.find_all(exp.Column))
    if not refs:
        return f"it names no column; {_FILTER_SHAPE}"
    for ref in refs:
        parts = [p.name for p in ref.parts]
        qualifier = ".".join(parts[:-1]).lower()
        if qualifier and qualifier not in own:
            if parts[0].lower() in cols:
                continue                       # a path into one of its struct columns
            return (f"{'.'.join(parts)} belongs to another table; only columns of "
                    f"{t['name']} may be used")
        if parts[-1].lower() not in cols:
            listed = ", ".join(c["name"] for c in t["columns"][:12])
            more = ", ..." if len(cols) > 12 else ""
            return (f"{parts[-1]!r} is not a column of {t['name']} (columns: {listed}{more}); "
                    "text values take single quotes")
        for part in ("table", "db", "catalog"):
            ref.set(part, None)
    return None


def _same_filter(existing: dict, node: exp.Expression, t: dict, dialect: str) -> bool:
    other = _parse_condition(dialect_text(existing.get("expr"), dialect), dialect)
    if isinstance(other, str) or _bind_columns(other, t):
        return False
    return _render(other, dialect).lower() == _render(node, dialect).lower()


def _filter_node(doc: dict, t: dict, expr: str | dict) -> exp.Expression | str:
    """The condition, bound to this table's columns, or why it is not one."""
    dialect = document_dialect(doc)
    node = _parse_condition(dialect_text(expr, dialect), dialect)
    if isinstance(node, str):
        return node
    return _check_shape(node, t) or _bind_columns(node, t) or node


@_statement
def filter_rule(tg: Target, table: str, expr: str | dict, reason: str, *,
                required: bool = False, scope: str = "all",
                by: str | Signer | None = None) -> dict[str, Any]:
    """Record a condition queries over a table must apply, or should mention."""
    doc = tg.doc
    t = find_table(doc, table)
    if t is None:
        return refused("filter", table, _unknown(doc, table))
    where, dialect = t["name"], document_dialect(doc)
    node = _filter_node(doc, t, expr)
    if required and not isinstance(node, str):
        node = _gone(t, where) or node
    if isinstance(node, str):
        return refused("filter", where, node)
    text = _render(node, dialect)
    # a map someone wrote for several dialects says more than the one checked here
    stored = expr if isinstance(expr, dict) and len(expr) > 1 else _dialect_sql(text, dialect)
    filters = ((t.get("knowledge") or {}).get("required_filters")) or []
    twin = next((f for f in filters if _same_filter(f, node, t, dialect)), None)
    if twin and (twin.get("enforcement") == "required" or not required):
        # an advisory restatement never loosens a filter that is required
        return _already("filter", "reviewed" if required else "applied", where)
    if required and tg.proposes:
        value = {"expr": stored, "enforcement": "required", "scope": scope}
        return _propose(tg, "filter", ("required_filter", where, value), reason,
                        ("parses", "is_condition", "columns_resolve"), by)
    if tg.annotations is not None:
        return _private_filter(tg, t, node, stored, reason)
    if twin:
        twin.update({"enforcement": "required", "reason": _clean(reason)})
    else:
        entry = {"expr": stored, "enforcement": "required" if required else "advisory",
                 "reason": _clean(reason), "scope": scope}
        t["knowledge"] = {**(t.get("knowledge") or {}), "required_filters": [*filters, entry]}
    if required:
        _mark_reviewed(t)
    _sign(t, f"set: required_filters ({'required' if required else 'advisory'}): {text}", by,
          "required_filters")
    return _result("filter", "reviewed" if required else "applied", where)


def _private_filter(tg: Target, t: dict, node: exp.Expression, stored: str | dict,
                    reason: str) -> dict[str, Any]:
    held = tg.held(t["name"]).get("advisory_filters") or []
    if any(_same_filter(f, node, t, document_dialect(tg.doc)) for f in held):
        return _already("filter", "applied", t["name"])
    entry = {"expr": stored, **({"reason": _clean(reason)} if _clean(reason) else {})}
    tg.row(t["name"])["advisory_filters"] = [*held, entry]
    return _result("filter", "applied", t["name"])


# -------------------------------------------------- deprecation and routing --

def _replacement(doc: dict, obj: dict, ref: str) -> tuple[dict, str] | str:
    """What `ref` names, as the validator spells it, or why it cannot replace `obj`."""
    hit = _find_object(doc, ref)
    if hit is None:
        m = _find_metric(doc, ref)
        if m is None:
            return ("the replacement must be a table, a table.column or a metric: "
                    + _unknown(doc, ref))
        hit = (m, m["name"])
    hit = (hit[0], hit[1].removeprefix("metrics/"))
    if hit[0] is obj:
        return "a table or column cannot replace itself"
    if hit[0].get("lifecycle") in _GONE:
        return f"the replacement {hit[1]} is itself {hit[0]['lifecycle']}"
    return hit


@_statement
def deprecate(tg: Target, target: str, replacement: str, reason: str,
              by: str | Signer | None = None) -> dict[str, Any]:
    """Take a table, column or metric out of use and name what replaces it."""
    doc = tg.doc
    hit = _find_object(doc, target)
    if hit is None:
        return refused("deprecate", target, _unknown(doc, target))
    obj, where = hit
    if obj.get("lifecycle") == "orphaned":
        return refused("deprecate", where, f"{where} is orphaned: the warehouse no longer has it")
    rep = _replacement(doc, obj, replacement)
    if isinstance(rep, str):
        return refused("deprecate", where, rep)
    held = obj.get("deprecation") or {}
    same = obj.get("lifecycle") == "deprecated" and held.get("replacement") == rep[1]
    if same and (tg.proposes or held.get("reason") == _clean(reason)):
        return _already("deprecate", "reviewed", where)
    if tg.proposes:
        return _propose(tg, "deprecate", ("deprecation", where, {"replacement": rep[1]}), reason,
                        ("target_resolves", "replacement_exists"), by)
    obj["lifecycle"] = "deprecated"
    obj["deprecation"] = {"replacement": rep[1], "reason": _clean(reason)}
    _sign(obj, f"set: lifecycle deprecated, replaced by {rep[1]}", by, "deprecation")
    return _result("deprecate", "reviewed", where)


def _route_problem(doc: dict, name: str, why: str | None) -> str | None:
    """What stops `name` being routed to, or (when `why` is given) away from."""
    t = find_table(doc, name)
    if t is None:
        return _unknown(doc, name)
    if why is not None:
        return None if _clean(why) else (
            f"say why {t['name']} should be avoided: --avoid {t['name']}:\"reason\"")
    if t.get("lifecycle") in _GONE:
        return f"{t['name']} is {t['lifecycle']}, so nothing may be routed to it"
    if t.get("modeling") == "inventory_only":
        return f"{t['name']} is listed but not modelled, so nothing may be routed to it"
    return None


def _route_tables(doc: dict, use: list[str], avoid: list[tuple[str, str]]) -> dict | str:
    """The routing lists with canonical names, or what is wrong with them."""
    asked: list[tuple[str, str | None]] = [*((n, None) for n in use), *avoid]
    problem = next((p for p in (_route_problem(doc, n, why) for n, why in asked) if p), None)
    if problem:
        return problem
    names = {n: t["name"] for n, _ in asked if (t := find_table(doc, n))}
    using = list(dict.fromkeys(names[n] for n in use))
    avoiding = [{"table": names[n], "reason": _clean(why)} for n, why in avoid]
    both = {a["table"] for a in avoiding} & set(using)
    if both:
        return f"{', '.join(sorted(both))} is listed under both use and avoid"
    if not using and not avoiding:
        return "name at least one table to use or to avoid"
    lists: dict[str, Any] = {"use": using} if using else {}
    return {**lists, "avoid": avoiding} if avoiding else lists


def _routing(tg: Target) -> list[dict]:
    if tg.annotations is not None:
        return tg.body.setdefault("routing", [])
    return tg.body.setdefault("repo_knowledge", {}).setdefault("routing", [])


def _entry_for(entries: list[dict] | None, intent: str) -> dict | None:
    return next((r for r in entries or [] if r["intent"].casefold() == intent.casefold()), None)


def _shared_route(doc: dict, intent: str) -> dict:
    routing = (doc["semantic_layer"].get("repo_knowledge") or {}).get("routing")
    return _entry_for(routing, intent) or {}


@_statement
def route(tg: Target, intent: str, use: list[str], avoid: list[tuple[str, str]],
          by: str | Signer | None = None) -> dict[str, Any]:
    """Say which tables answer an intent and which look right but are not."""
    intent = _clean(intent)
    where = f"routing: {intent}"
    if not intent:
        return refused("route", where, "the intent is empty")
    lists = _route_tables(tg.doc, use, avoid)
    if isinstance(lists, str):
        return refused("route", where, lists)
    if tg.proposes:
        return _route_privately(tg, intent, lists, by)
    entry = _entry_for((tg.body.get("repo_knowledge") or {}).get("routing"), intent)
    if entry is None:
        entry = {"intent": intent}
        _routing(tg).append(entry)
        detail = "set: routing"
    else:
        # one intent, one answer: two entries for it would leave the reader
        # to choose, which is the question the entry exists to settle
        old = {k: entry[k] for k in ("use", "avoid") if entry.get(k)}
        if old == lists:
            return _already("route", "reviewed", where)
        detail = f"set: routing, replacing: {old}"
        for k in ("use", "avoid", "confidence"):
            entry.pop(k, None)
    entry.update(lists)
    _mark_reviewed(entry)
    _sign(entry, detail, by)
    return _result("route", "reviewed", where)


def _route_privately(tg: Target, intent: str, lists: dict[str, Any],
                     by: str | Signer | None) -> dict[str, Any]:
    """A route from someone who does not own the layer: `use` is theirs, `avoid` is everyone's."""
    where = f"routing: {intent}"
    if lists.get("use") and tg.annotations is None:
        return refused("route", where, "which table to use has no proposal form; the layer's "
                                       "owner states it with `semlayer annotate LAYER route`")
    done = [avoid_table(tg, intent, a["table"], a["reason"], by) for a in lists.get("avoid", [])]
    ids = [i for r in done for i in r.get("proposals", [])]
    used = _use_privately(tg, intent, lists["use"]) if lists.get("use") else False
    if not ids:
        return (_result("route", "applied", where) if used
                else _already("route", "applied", where))
    fresh = any(r["written"] for r in done)
    reason = ("; ".join(r["reason"] for r in done if r["reason"]) or None)
    if used:
        reason = "the tables to use took effect for you; the ones to avoid wait for review"
    return {**_result("route", "proposal", where, written=fresh or used, reason=reason),
            "proposals": ids}


def _use_privately(tg: Target, intent: str, use: list[str]) -> bool:
    """Record the tables to use for an intent; False when that is already what is said."""
    entry = _entry_for(tg.body.get("routing"), intent)
    if (entry or _shared_route(tg.doc, intent)).get("use") == use:
        return False
    if entry is None:
        entry = {"intent": intent}
        _routing(tg).append(entry)
    entry["use"] = use
    return True


@_statement
def avoid_table(tg: Target, intent: str, table: str, why: str,
                by: str | Signer | None = None) -> dict[str, Any]:
    """Add one table to avoid for an intent, leaving the rest of its entry as it is."""
    intent, why = _clean(intent), _clean(why)
    t = find_table(tg.doc, table)
    if t is None:
        return refused("route", table, _unknown(tg.doc, table))
    name = t["name"]
    if not intent or not why:
        return refused("route", name, "an intent and a reason to avoid the table are both needed")
    shared = _shared_route(tg.doc, intent)
    if any(a["table"] == name for a in shared.get("avoid") or []):
        return _already("route", "reviewed", name)
    if tg.proposes:
        value = {"intent": intent, "table": name, "reason": why}
        return _propose(tg, "route", ("routing_avoid", name, value), "", ("target_resolves",), by)
    if [name] == shared.get("use"):
        return refused("route", name, f"it is the only table the layer uses for {intent!r}; "
                                      "state the whole route instead")
    entry = shared
    if not entry:
        entry = {"intent": intent}
        _routing(tg).append(entry)
    if name in (entry.get("use") or []):
        entry["use"] = [u for u in entry["use"] if u != name]
    entry["avoid"] = [*(entry.get("avoid") or []), {"table": name, "reason": why}]
    _mark_reviewed(entry)
    _sign(entry, f"set: routing, avoid {name}", by)
    return _result("route", "reviewed", name)


# ------------------------------------------------------------ keys and types --

def _write_edge(sl: dict, child: str, column: str, parent: str, key: str,
                relationship: str, by: str | Signer | None) -> None:
    """Make child.column -> parent.key the one live join from that column.

    Joins are compiled from `relationships`, not from the column's own
    `foreign_key`, so writing only the column would record a key nothing can
    traverse. An edge from the same column to somewhere else is deprecated
    rather than removed: re-inference keeps it, and so does not find it again.
    """
    rels = sl.setdefault("relationships", [])
    mine = [r for r in rels if not r.get("same_entity")
            and r["from"] == {"table": child, "columns": [column]}]
    end = {"table": parent, "columns": [key]}
    detail = f"set: {child}.{column} joins {parent}.{key}"
    edge = next((r for r in mine if r["to"] == end), None)
    for r in mine:
        if r is not edge and r.get("lifecycle") not in _GONE:
            r["lifecycle"] = "deprecated"
            _sign(r, f"set: not a join path; {child}.{column} joins {parent}.{key}", by)
    if edge is None:
        # the name Link gives this edge: a merge matches edges by name and ends,
        # and one it failed to match would be added again as a second path
        edge = {"name": f"{child}_to_{parent}", "from": {"table": child, "columns": [column]},
                "to": end, "cardinality": relationship, "join_type": "left",
                "fanout_risk": relationship != "one_to_one"}
        rels.append(edge)
    edge.pop("confidence", None)
    _mark_reviewed(edge)
    _sign(edge, detail, by)


def _fk_recorded(sl: dict, t: dict, c: dict, parent: str, key: str) -> bool:
    return (c.get("entity_role") == "foreign_key" and c.get("lifecycle") in _SETTLED
            and (c.get("foreign_key") or {}).get("references") == f"{parent}.{key}"
            and any(r["from"] == {"table": t["name"], "columns": [c["name"]]}
                    and r["to"] == {"table": parent, "columns": [key]}
                    and r.get("lifecycle") in _SETTLED
                    for r in sl.get("relationships") or []))


def _fk_problem(ends: tuple[tuple[dict, dict], tuple[dict, dict]],
                relationship: str) -> str | None:
    """What stops a (table, column) pair being a key into another."""
    (t, c), (p, k) = ends
    if relationship not in ("many_to_one", "one_to_one"):
        return "a foreign key points at one row: relationship is many_to_one or one_to_one"
    if k is c:
        return "a column cannot reference itself"
    named = ((t, t["name"]), (c, f"{t['name']}.{c['name']}"),
             (p, p["name"]), (k, f"{p['name']}.{k['name']}"))
    return next((w for w in (_gone(o, n) for o, n in named) if w), None)


@_statement
def fk(tg: Target, target: str, references: str, by: str | Signer | None = None,
       relationship: str = "many_to_one", reason: str = "") -> dict[str, Any]:
    """Record that a column is a key into another table, and the join it implies."""
    child, parent = find_column(tg.doc, target), find_column(tg.doc, references)
    if child is None:
        return refused("fk", target, _unknown(tg.doc, target))
    (t, c), sl = child, tg.doc["semantic_layer"]
    where = f"{t['name']}.{c['name']}"
    why = (_fk_problem((child, parent), relationship) if parent
           else "references takes TABLE.COL: " + _unknown(tg.doc, references))
    if why or parent is None:
        return refused("fk", where, str(why))
    p, k = parent
    if _fk_recorded(sl, t, c, p["name"], k["name"]):
        return _already("fk", "reviewed", where)
    if tg.proposes:
        value = {"references": f"{p['name']}.{k['name']}", "relationship": relationship}
        return _propose(tg, "fk", ("foreign_key", where, value), reason, ("columns_resolve",), by)
    _write_fk(sl, t, c, p["name"], k["name"], relationship, by)
    return _result("fk", "reviewed", where)


def _write_fk(sl: dict, t: dict, c: dict, parent: str, key: str,
              relationship: str, by: str | Signer | None) -> None:
    ref = f"{parent}.{key}"
    c["entity_role"] = "foreign_key"
    c["foreign_key"] = {"references": ref, "relationship": relationship}
    if c.get("semantic_type") in (None, "unknown"):
        c["semantic_type"] = "identifier"
    c.pop("aggregations", None)            # a key is not summed
    c.pop("confidence", None)              # a person said so; there is no estimate
    if c.get("provenance"):
        # the engine's own open question about this column has been answered
        c["provenance"] = [x for x in c["provenance"]
                           if "REVIEW-QUEUED" not in x.get("detail", "")]
    _mark_reviewed(c)
    _sign(c, f"set: foreign_key -> {ref}", by, "foreign_key")
    _write_edge(sl, t["name"], c["name"], parent, key, relationship, by)


@_statement
def set_type(tg: Target, target: str, value: str, by: str | Signer | None = None,
             reason: str = "") -> dict[str, Any]:
    """Set a column's type and role, or a table's kind, as a review `set` verdict does."""
    from semlayer import review

    doc = tg.doc
    table = find_table(doc, target)
    hit = None if table else find_column(doc, target)
    if not table and not hit:
        return refused("type", target, _unknown(doc, target))
    if hit:
        obj, name, column = hit[1], hit[0]["name"], hit[1]["name"]
        where = f"{name}.{column}"
        why = review._check_set_column(value)
        held = f"{obj.get('semantic_type')}/{obj.get('entity_role')}"
        was = review.describe_column(obj.get("semantic_type"), obj.get("entity_role"))
    else:
        assert table is not None
        obj, name, column = table, table["name"], None
        where, why, held = name, review._check_set_table(value), str(table.get("table_type"))
        was = review.describe_table(table.get("table_type"))
    why = why or _gone(obj, where)
    if why:
        return refused("type", where, why)
    if held == value and (obj.get("lifecycle") in _SETTLED or tg.proposes):
        return _already("type", "reviewed", where)
    if tg.proposes:
        st, _, role = value.partition("/")
        claim: tuple[str, str, dict] = (
            ("column_type", where, {"semantic_type": st, "entity_role": role}) if column
            else ("table_type", where, {"table_type": value}))
        return _propose(tg, "type", claim, reason, ("target_resolves", "vocabulary"), by)
    review._set_claim(obj, review.ReviewItem("low_confidence", name, column, held, ""), value, was)
    # `_set_claim` signs as whoever last called `set_author`; sign this one as
    # the person who made the statement
    detail = obj["provenance"].pop()["detail"]
    _sign(obj, detail, by, "semantic_type" if column else "table_type")
    return _result("type", "reviewed", where)


@_statement
def decode(tg: Target, target: str, value: str | int | float | bool, meaning: str,
           by: str | Signer | None = None, reason: str = "") -> dict[str, Any]:
    """Say what one stored value of a column means."""
    hit = find_column(tg.doc, target)
    if hit is None:
        return refused("decode", target, _unknown(tg.doc, target))
    c, where, meaning = hit[1], f"{hit[0]['name']}.{hit[1]['name']}", _clean(meaning)
    if not meaning:
        return refused("decode", where, "the meaning is empty")
    why = _gone(c, where)
    if why:
        return refused("decode", where, why)
    held = c.get("enum_values") or []
    old = next((e for e in held if str(e["value"]) == str(value)), None)
    if old and old["meaning"] == meaning and old["decode_source"] != "llm_guess":
        return _already("decode", "reviewed", where)
    stored = old["value"] if old else value
    if tg.proposes:
        return _propose(tg, "decode", ("enum_decode", where, {"value": stored, "meaning": meaning}),
                        reason, ("target_resolves",), by)
    entry = {"value": stored, "meaning": meaning, "decode_source": "human"}
    c["enum_values"] = [entry if e is old else e for e in held] if old else [*held, entry]
    _mark_reviewed(c)
    _sign(c, f"set: {stored} means {meaning}", by, "enum_values")
    return _result("decode", "reviewed", where)


# ------------------------------------------------------------------- metrics --

_NOT_AUTHORED = ("confidence", "provenance", "lifecycle", "conflicts", "generated_by")


def _metric_problem(doc: dict, value: dict) -> str | None:
    """Why this definition could not join the layer, or None.

    The validator already knows every rule a metric has to meet, so it is
    asked: whatever it says about the layer with the metric and not about the
    layer without it is what is wrong with the metric.
    """
    from semlayer.validate import validate_document

    sl = doc["semantic_layer"]
    trial = {"semantic_layer": {**sl, "metrics": [*(sl.get("metrics") or []), value],
                                "proposals": []}}
    errors = validate_document(trial).errors
    if errors:
        before = set(validate_document(doc).errors)
        fresh = [e for e in errors if e not in before]
        if fresh:
            return f"that is not a metric this layer can hold: {fresh[0]}"
    hit = find_column(doc, str(value.get("measure") or ""))
    if value.get("filter") and hit:
        node = _filter_node(doc, hit[0], value["filter"])
        return f"its filter: {node}" if isinstance(node, str) else None
    return None


@_statement
def metric(tg: Target, name: str, definition: dict, by: str | Signer | None = None,
           reason: str = "") -> dict[str, Any]:
    """Define a new metric, as a spec-shaped `metrics[]` entry."""
    name = _clean(name.removeprefix("metrics/") or str(definition.get("name") or ""))
    where = f"metrics/{name}"
    if not name:
        return refused("metric", where, "the metric needs a name")
    if definition.get("name", name) != name:
        return refused("metric", where, f"the definition is named {definition['name']!r}")
    value = {"name": name, **{k: v for k, v in definition.items()
                              if k not in _NOT_AUTHORED and k != "name"}}
    if _find_metric(tg.doc, name):
        return refused("metric", where, "a metric with that name already exists")
    why = _metric_problem(tg.doc, value)
    if why:
        return refused("metric", where, why)
    if tg.proposes:
        return _propose(tg, "metric", ("metric", where, value), reason,
                        ("name_is_new", "references_resolve"), by)
    entry = {**copy.deepcopy(value), "lifecycle": "reviewed"}
    _sign(entry, f"set: defined {name}", by)
    tg.body.setdefault("metrics", []).append(entry)
    return _result("metric", "reviewed", where)


# -------------------------------------------------------------- saved queries --

def _reads(doc: dict, node: exp.Expression, dialect: str, table: str) -> bool:
    from semlayer.lint import _Layer

    layer = _Layer(doc, dialect)
    return any(layer.key_for(f"{x.db}.{x.name}" if x.db else x.name) == table.lower()
               for x in node.find_all(exp.Table))


def _query_problem(doc: dict, table: str, sql: str,
                   dialect: str) -> tuple[str | None, list[dict]]:
    """Why this SQL cannot stand as a verified answer, with the lint errors behind it."""
    from semlayer.agent_query import select_only
    from semlayer.lint import lint_sql

    errors = [f for f in lint_sql(doc, sql, dialect)["findings"] if f["severity"] == "error"]
    if errors:
        told = "; ".join(f["message"] + (f" ({f['fix']})" if f.get("fix") else "")
                         for f in errors)
        return f"the SQL fails the layer's own checks: {told}", errors
    if select_only(sql, dialect):
        return "the file must hold one read-only SELECT", []
    node = cast(exp.Expression, sqlglot.parse_one(sql, read=dialect))
    return (None if _reads(doc, node, dialect, table) else f"the SQL does not read {table}"), []


@_statement
def query(tg: Target, table: str, question: str, sql: str | dict,
          by: str | Signer | None = None) -> dict[str, Any]:
    """Attach a question and the SQL that answers it to a table.

    From the layer's owner it is verified. In an annotations document it never
    is: nobody but its author has read it.
    """
    doc = tg.doc
    t = find_table(doc, table)
    if t is None:
        return refused("query", table, _unknown(doc, table))
    dialect = document_dialect(doc)
    where, question = t["name"], _clean(question)
    sql = dialect_text(sql, dialect).strip().rstrip(";").rstrip()
    if not question or not sql:
        return refused("query", where, "both a question and its SQL are needed")
    why, errors = _query_problem(doc, where, sql, dialect)
    if why:
        return {**refused("query", where, why), "findings": errors}
    held = ((t.get("knowledge") or {}).get("common_queries")) or []
    stored = _dialect_sql(sql, dialect)
    old = next((q for q in held if q["question"].casefold() == question.casefold()), None)
    if old and old.get("verified") and old["sql"] == stored:
        return _already("query", "reviewed", where)
    if tg.proposes:
        return _private_query(tg, where, question, stored)
    now = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
    entry = {"question": question, "sql": stored, "verified": True, "verified_by": _signer(by).by,
             "verified_at": now, "source": "human", "lifecycle": "reviewed"}
    _sign(entry, f"set: common_queries, replacing: {old['sql']}" if old
          else "set: common_queries", by)
    t["knowledge"] = {**(t.get("knowledge") or {}),
                      "common_queries": [*(q for q in held if q is not old), entry]}
    return _result("query", "reviewed", where)


def _private_query(tg: Target, where: str, question: str, stored: str | dict) -> dict[str, Any]:
    if tg.annotations is None:
        return refused("query", where, "a saved query has no proposal form")
    held = tg.held(where).get("common_queries") or []
    entry = {"question": question, "sql": stored}
    if entry in held:
        return _already("query", "applied", where)
    kept = [q for q in held if q["question"].casefold() != question.casefold()]
    tg.row(where)["common_queries"] = [*kept, entry]
    return _result("query", "applied", where)


# ------------------------------------------------------- any statement by name --

# kind -> (fields it needs, fields it may have). A bare string stands for the
# one field of a kind that needs only one.
FIELDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "note": (("text",), ()),
    "describe": (("text",), ()),
    "synonym": (("aliases",), ()),
    "hide": ((), ()),
    "filter": (("expr",), ("enforcement", "scope", "reason")),
    "deprecate": (("replacement",), ("reason",)),
    "route": ((), ("intent", "use", "avoid")),
    "fk": (("references",), ("relationship",)),
    "type": ((), ("semantic_type", "entity_role", "table_type")),
    "query": (("question", "sql"), ()),
    "metric": (("type",), ()),              # and whatever else the spec gives a metric
    "decode": (("value", "meaning"), ("decode_source",)),
    "avoid": (("intent", "reason"), ("table",)),
}
KINDS = tuple(k for k in FIELDS if k != "avoid")        # `avoid` is one half of a route

# The names the format gives the same claims, once they are proposals.
_PROPOSED_AS = {
    "required_filter": "filter", "deprecation": "deprecate", "foreign_key": "fk",
    "column_type": "type", "table_type": "type", "description": "describe",
    "routing_avoid": "avoid", "enum_decode": "decode", "metric": "metric",
}


def _fields(kind: str, value: Any) -> dict[str, Any] | str:
    """The statement's fields by name, or what is wrong with them."""
    needs, may = FIELDS[kind]
    if kind == "synonym" and isinstance(value, list):
        value = {"aliases": value}
    if isinstance(value, str):
        if kind == "type":
            st, sep, role = value.partition("/")
            value = {"semantic_type": st, "entity_role": role} if sep else {"table_type": value}
        elif len(needs) == 1 and kind != "metric":
            value = {needs[0]: value}
    if value is None:
        value = {}
    if not isinstance(value, dict):
        return f"{kind} takes an object with: {', '.join([*needs, *may]) or 'nothing'}"
    missing = [k for k in needs if value.get(k) in (None, "", [])]
    unknown = [] if kind == "metric" else [k for k in value if k not in (*needs, *may)]
    if missing or unknown:
        wrong = [f"missing {', '.join(missing)}"] if missing else []
        wrong += [f"unknown {', '.join(map(str, unknown))}"] if unknown else []
        allowed = f"needs {', '.join(needs) or 'no field'}"
        return f"{kind} {allowed}" + (f"; may have {', '.join(may)}" if may else "") + \
            f" ({'; '.join(wrong)})"
    return value


def _listed(raw: Any) -> str | list[str]:
    """Text as it is, a list as text, and anything else as the text of itself."""
    return [str(x) for x in raw] if isinstance(raw, list) else str(raw)


def _avoids(raw: Any) -> list[tuple[str, str]] | None:
    """`[{table, reason}]` as pairs, or None when it is not that."""
    if not isinstance(raw, list) or not all(isinstance(a, dict) and a.get("table") for a in raw):
        return None
    return [(str(a["table"]), str(a.get("reason") or "")) for a in raw]


def _state_route(tg: Target, target: str, v: dict, by: str | Signer | None) -> dict[str, Any]:
    use, avoid = _listed(v.get("use") or []), _avoids(v.get("avoid") or [])
    intent = str(v.get("intent") or target)
    if avoid is None:
        return refused("route", intent, 'avoid is a list of {"table": ..., "reason": ...}')
    return route(tg, intent, [use] if isinstance(use, str) else use, avoid, by)


def _state_filter(tg: Target, target: str, v: dict, reason: str,
                  by: str | Signer | None) -> dict[str, Any]:
    enforcement, scope = v.get("enforcement", "advisory"), v.get("scope", "all")
    if enforcement not in ("required", "advisory") or scope not in ("all", "measures"):
        return refused("filter", target, "enforcement is required or advisory; scope is all "
                                         "or measures")
    return filter_rule(tg, target, v["expr"], v.get("reason") or reason,
                       required=enforcement == "required", scope=scope, by=by)


def _type_value(v: dict) -> str:
    return str(v["table_type"]) if v.get("table_type") else \
        f"{v.get('semantic_type', '')}/{v.get('entity_role', '')}"


def state(tg: dict | Target, kind: str, target: str, value: Any = None, reason: str = "",
          by: str | Signer | None = None) -> dict[str, Any]:
    """Make any statement by name: one of `KINDS`, or a proposal's kind.

    `value` holds the fields `FIELDS` lists for the kind.
    """
    tg = tg if isinstance(tg, Target) else Target.layer(tg)
    name = _PROPOSED_AS.get(kind, kind)
    if name not in FIELDS:
        return refused(kind, target, f"there is no {kind!r} statement; kinds: {', '.join(KINDS)}")
    v = _fields(name, value)
    if isinstance(v, str):
        return refused(name, target, v)
    why = str(v.get("reason") or reason) if name != "metric" else reason
    return {
        "note": lambda: note(tg, target, str(v["text"]), by),
        "describe": lambda: describe(tg, target, str(v["text"]), by, why),
        "synonym": lambda: synonym(tg, target, _listed(v["aliases"]), by),
        "hide": lambda: hide(tg, target),
        "filter": lambda: _state_filter(tg, target, v, reason, by),
        "deprecate": lambda: deprecate(tg, target, str(v["replacement"]), why, by),
        "route": lambda: _state_route(tg, target, v, by),
        "fk": lambda: fk(tg, target, str(v["references"]), by,
                         v.get("relationship") or "many_to_one", why),
        "type": lambda: set_type(tg, target, _type_value(v), by, why),
        "query": lambda: query(tg, target, str(v["question"]), v["sql"], by),
        "metric": lambda: metric(tg, target, v, by, why),
        "decode": lambda: decode(tg, target, v["value"], str(v["meaning"]), by, why),
        "avoid": lambda: avoid_table(tg, str(v["intent"]), target, str(v["reason"]), by),
    }[name]()


# ------------------------------------------------------ accepting a proposal --

PROPOSAL_DETAIL_RE = re.compile(r"^proposal p-[0-9a-f]{8} by ")


def accept_proposal(doc: dict, proposal: dict, by: str | None,
                    signal: str = "human") -> dict[str, Any]:
    """Write a proposal's value onto its target, checked again as if it were new.

    The layer may have moved since it was made. A refusal comes back like any
    other, and nothing is written.
    """
    who = Signer(by, signal, f"proposal {proposal['id']} by {proposal['by']}")
    return state(Target.layer(doc), proposal["kind"], proposal["target"],
                 copy.deepcopy(proposal["value"]), proposal.get("reason") or "", who)


def why_not_accept(doc: dict, proposal: dict) -> str | None:
    """Why accepting this proposal would fail or break the layer, or None. Changes nothing."""
    from semlayer.validate import validate_document

    trial = copy.deepcopy(doc)
    # its own entry goes: an accepted metric exists, which a pending one may not
    trial["semantic_layer"]["proposals"] = [
        p for p in trial["semantic_layer"].get("proposals") or [] if p["id"] != proposal["id"]]
    done = accept_proposal(trial, proposal, None)
    if done["cell"] == "refused":
        return str(done["reason"])
    errors = validate_document(trial).errors
    before = set(validate_document(doc).errors) if errors else set()
    fresh = [e for e in errors if e not in before]
    return f"the document would no longer validate: {fresh[0]}" if fresh else None
