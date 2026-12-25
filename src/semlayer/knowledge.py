# SPDX-License-Identifier: FSL-1.1-ALv2
"""Statements about a layer, written into it by the person who owns it.

`review` answers questions the engine asked. This module is for what nobody
asked: the filter every finance query needs, the table that was replaced, the
join no naming rule could find. Each kind of statement is one function that
takes the document, checks what it was told against that document, and either
writes it or says why not. A layer is read by compilers and agents that act on
it, so a statement that names a column that does not exist, or a filter that
is not a condition, is refused here rather than discovered in somebody's SQL.

Every function returns the same dict: `written`, `kind`, `cell`, `where`,
`reason`. The cell says what the write means:

- `applied`: prose and names. Nothing compiles from it, so the object keeps
  whatever lifecycle it had.
- `reviewed`: a claim something acts on. The object is marked `reviewed`, the
  same standing a review verdict gives it, and re-inference keeps it.
- `refused`: nothing was written, and `reason` says what would be accepted.

The functions mutate the document in memory and never touch a file or print.
"""

from __future__ import annotations

import datetime as _dt
import difflib
from typing import Any, cast

import sqlglot
from sqlglot import exp

NOTES_PER_TABLE = 10
NOTE_CHARS = 300

# The dialects a `dialect_sql` map may be keyed by, less `ansi`, which sqlglot
# has no writer for. An expression that reads the same in all of them needs no
# dialect tag.
_SPEC_DIALECTS = ("snowflake", "bigquery", "databricks", "postgres", "duckdb")
_GONE = ("deprecated", "orphaned")
_SETTLED = ("reviewed", "certified")


# ------------------------------------------------------------------ results --

def _result(kind: str, cell: str, where: str, *, written: bool = True,
            reason: str | None = None) -> dict[str, Any]:
    return {"written": written, "kind": kind, "cell": cell, "where": where, "reason": reason}


def refused(kind: str, where: str, reason: str) -> dict[str, Any]:
    """The answer for a statement that was not written, and why."""
    return _result(kind, "refused", where, written=False, reason=reason)


def _already(kind: str, cell: str, where: str) -> dict[str, Any]:
    return _result(kind, cell, where, written=False, reason="already recorded")


# ------------------------------------------------------------- shared pieces --

def _sign(obj: dict, detail: str, by: str | None) -> None:
    # TODO(format 0.7.0): `provenance_entry` gains a `field` key; until then
    # the field a person wrote is named at the front of `detail`.
    #
    # `set: ` is the prefix `review.decisions` reads back as a verdict. Details
    # without it must not quote the user's text: the reader falls back to
    # looking for the words "accept" and "reject" in it.
    entry = {"signal": "human", "date": _dt.date.today().isoformat()}
    if by:
        entry["by"] = by
    entry["detail"] = detail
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
    """A table or a column, with its canonical reference."""
    t = find_table(doc, ref)
    if t:
        return t, t["name"]
    hit = find_column(doc, ref)
    return (hit[1], f"{hit[0]['name']}.{hit[1]['name']}") if hit else None


def _unknown(doc: dict, ref: str) -> str:
    """Why `ref` was not found, with the nearest names that do exist."""
    tables = doc["semantic_layer"].get("tables") or []
    names = [t["name"] for t in tables]
    owner = next((t for t in sorted(tables, key=lambda t: -len(t["name"]))
                  if ref.casefold().startswith(t["name"].casefold() + ".")), None)
    if owner:
        names = [f"{owner['name']}.{c['name']}" for c in owner["columns"]]
    near = difflib.get_close_matches(ref, names, n=3)
    tail = f"; did you mean {', '.join(near)}?" if near else ""
    return f"{ref!r} is not in this document{tail}"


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


def _dialect_sql(node: exp.Expression, dialect: str, text: str) -> str | dict[str, str]:
    """`text` as the format stores it: plain when every dialect agrees, else tagged."""
    same = len({_render(node, d) for d in _SPEC_DIALECTS}) == 1
    return text if same else {dialect: text}


# --------------------------------------------------------- prose and synonyms --

def add_usage_note(table: dict, text: str) -> str:
    """Append one usage note within the caps: written, truncated, duplicate, full or empty.

    The caps exist because every note on a table is put in front of an agent
    each time that table comes up.
    """
    text = _clean(text)
    if not text:
        return "empty"
    cut = text[:NOTE_CHARS - 1].rstrip() + "…" if len(text) > NOTE_CHARS else text
    notes = (table.get("knowledge") or {}).get("usage_notes") or []
    if cut.casefold() in {n.casefold() for n in notes}:
        return "duplicate"
    if len(notes) >= NOTES_PER_TABLE:
        return "full"
    table["knowledge"] = {**(table.get("knowledge") or {}), "usage_notes": [*notes, cut]}
    return "truncated" if cut != text else "written"


def note(doc: dict, table: str, text: str, by: str | None = None) -> dict[str, Any]:
    """Add a usage note to a table."""
    t = find_table(doc, table)
    if t is None:
        return refused("note", table, _unknown(doc, table))
    where = t["name"]
    status = add_usage_note(t, text)
    if status == "empty":
        return refused("note", where, "the note is empty")
    if status == "full":
        return refused("note", where, f"it already has {NOTES_PER_TABLE} usage notes, which is "
                                      "the limit; remove one in the file first")
    if status == "duplicate":
        return _already("note", "applied", where)
    _sign(t, "added to usage_notes", by)
    reason = f"truncated to {NOTE_CHARS} characters" if status == "truncated" else None
    return _result("note", "applied", where, reason=reason)


def describe(doc: dict, target: str, text: str, by: str | None = None) -> dict[str, Any]:
    """Describe a table or column; replacing a description is a reviewed change."""
    text = _clean(text)
    hit = _find_object(doc, target)
    if hit is None:
        return refused("describe", target, _unknown(doc, target))
    obj, where = hit
    if not text:
        return refused("describe", where, "the description is empty")
    old = obj.get("description")
    if old == text:
        return _already("describe", "applied", where)
    if not old:
        obj["description"] = text
        _sign(obj, "added to description", by)
        return _result("describe", "applied", where)
    why = _gone(obj, where)
    if why:
        return refused("describe", where, why)
    obj["description"] = text
    _mark_reviewed(obj)
    _sign(obj, f"set: description, replacing: {old}", by)
    return _result("describe", "reviewed", where)


def synonym(doc: dict, target: str, aliases: str, by: str | None = None) -> dict[str, Any]:
    """Add other names (comma-separated) for a table, a column or `metrics/NAME`."""
    if target.startswith("metrics/"):
        m = _find_metric(doc, target)
        hit = (m, f"metrics/{m['name']}") if m else None
    else:
        hit = _find_object(doc, target)
    if hit is None:
        return refused("synonym", target, _unknown(doc, target))
    obj, where = hit
    wanted = [a for a in (_clean(x) for x in aliases.split(",")) if a]
    if not wanted:
        return refused("synonym", where, "no alias was given")
    have = {obj["name"].casefold(), *(s.casefold() for s in obj.get("synonyms") or [])}
    new = []
    for a in wanted:
        if a.casefold() not in have:
            have.add(a.casefold())
            new.append(a)
    if not new:
        return _already("synonym", "applied", where)
    obj["synonyms"] = [*(obj.get("synonyms") or []), *new]
    _sign(obj, "added to synonyms", by)
    return _result("synonym", "applied", where)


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
    raw = existing.get("expr")
    text = raw.get(dialect) or next(iter(raw.values()), "") if isinstance(raw, dict) else raw
    other = _parse_condition(str(text or ""), dialect)
    if isinstance(other, str) or _bind_columns(other, t):
        return False
    return _render(other, dialect).lower() == _render(node, dialect).lower()


def filter_rule(doc: dict, table: str, expr: str, reason: str, *,
                required: bool = False, by: str | None = None) -> dict[str, Any]:
    """Record a condition queries over a table must apply, or should mention."""
    t = find_table(doc, table)
    if t is None:
        return refused("filter", table, _unknown(doc, table))
    where, dialect = t["name"], document_dialect(doc)
    node = _parse_condition(expr, dialect)
    if isinstance(node, str):
        return refused("filter", where, node)
    why = _check_shape(node, t) or _bind_columns(node, t) or (_gone(t, where) if required else None)
    if why:
        return refused("filter", where, why)
    text = _render(node, dialect)
    enforcement = "required" if required else "advisory"
    filters = ((t.get("knowledge") or {}).get("required_filters")) or []
    twin = next((f for f in filters if _same_filter(f, node, t, dialect)), None)
    if twin and (twin.get("enforcement") == "required" or not required):
        # an advisory restatement never loosens a filter that is required
        return _already("filter", "reviewed" if required else "applied", where)
    if twin:
        twin.update({"enforcement": enforcement, "reason": _clean(reason)})
    else:
        entry = {"expr": _dialect_sql(node, dialect, text), "enforcement": enforcement,
                 "reason": _clean(reason), "scope": "all"}
        t["knowledge"] = {**(t.get("knowledge") or {}), "required_filters": [*filters, entry]}
    if required:
        _mark_reviewed(t)
    _sign(t, f"set: required_filters ({enforcement}): {text}", by)
    return _result("filter", "reviewed" if required else "applied", where)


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
    if hit[0] is obj:
        return "a table or column cannot replace itself"
    if hit[0].get("lifecycle") in _GONE:
        return f"the replacement {hit[1]} is itself {hit[0]['lifecycle']}"
    return hit


def deprecate(doc: dict, target: str, replacement: str, reason: str,
              by: str | None = None) -> dict[str, Any]:
    """Take a table or column out of use and name what replaces it."""
    hit = _find_object(doc, target)
    if hit is None:
        return refused("deprecate", target, _unknown(doc, target))
    obj, where = hit
    if obj.get("lifecycle") == "orphaned":
        return refused("deprecate", where, f"{where} is orphaned: the warehouse no longer has it")
    rep = _replacement(doc, obj, replacement)
    if isinstance(rep, str):
        return refused("deprecate", where, rep)
    block = {"replacement": rep[1], "reason": _clean(reason)}
    if obj.get("lifecycle") == "deprecated" and obj.get("deprecation") == block:
        return _already("deprecate", "reviewed", where)
    obj["lifecycle"] = "deprecated"
    obj["deprecation"] = block
    _sign(obj, f"set: lifecycle deprecated, replaced by {rep[1]}", by)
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


def route(doc: dict, intent: str, use: list[str], avoid: list[tuple[str, str]],
          by: str | None = None) -> dict[str, Any]:
    """Say which tables answer an intent and which look right but are not."""
    intent = _clean(intent)
    where = f"routing: {intent}"
    if not intent:
        return refused("route", where, "the intent is empty")
    lists = _route_tables(doc, use, avoid)
    if isinstance(lists, str):
        return refused("route", where, lists)
    sl = doc["semantic_layer"]
    routing = sl.setdefault("repo_knowledge", {}).setdefault("routing", [])
    entry = next((r for r in routing if r["intent"].casefold() == intent.casefold()), None)
    if entry is None:
        entry = {"intent": intent}
        routing.append(entry)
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


# ------------------------------------------------------------ keys and types --

def _write_edge(sl: dict, child: str, column: str, parent: str, key: str,
                by: str | None) -> None:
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
                "to": end, "cardinality": "many_to_one", "join_type": "left",
                "fanout_risk": True}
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


def fk(doc: dict, target: str, references: str, by: str | None = None) -> dict[str, Any]:
    """Record that a column is a key into another table, and the join it implies."""
    child = find_column(doc, target)
    if child is None:
        return refused("fk", target, _unknown(doc, target))
    t, c = child
    where = f"{t['name']}.{c['name']}"
    parent = find_column(doc, references)
    if parent is None:
        return refused("fk", where, "--references takes TABLE.COL: " + _unknown(doc, references))
    p, k = parent
    ref = f"{p['name']}.{k['name']}"
    if k is c:
        return refused("fk", where, "a column cannot reference itself")
    why = next((w for w in (_gone(t, t["name"]), _gone(c, where), _gone(p, p["name"]),
                            _gone(k, ref)) if w), None)
    if why:
        return refused("fk", where, why)
    sl = doc["semantic_layer"]
    if _fk_recorded(sl, t, c, p["name"], k["name"]):
        return _already("fk", "reviewed", where)
    c["entity_role"] = "foreign_key"
    c["foreign_key"] = {"references": ref, "relationship": "many_to_one"}
    if c.get("semantic_type") in (None, "unknown"):
        c["semantic_type"] = "identifier"
    c.pop("aggregations", None)            # a key is not summed
    c.pop("confidence", None)              # a person said so; there is no estimate
    if c.get("provenance"):
        # the engine's own open question about this column has been answered
        c["provenance"] = [x for x in c["provenance"]
                           if "REVIEW-QUEUED" not in x.get("detail", "")]
    _mark_reviewed(c)
    _sign(c, f"set: foreign_key -> {ref}", by)
    _write_edge(sl, t["name"], c["name"], p["name"], k["name"], by)
    return _result("fk", "reviewed", where)


def set_type(doc: dict, target: str, value: str, by: str | None = None) -> dict[str, Any]:
    """Set a column's semantic type and role, exactly as a review `set` verdict does."""
    from semlayer import review

    hit = find_column(doc, target)
    if hit is None:
        return refused("type", target, _unknown(doc, target))
    t, c = hit
    where = f"{t['name']}.{c['name']}"
    why = review._check_set_column(value) or _gone(c, where)
    if why:
        return refused("type", where, why)
    held = f"{c.get('semantic_type')}/{c.get('entity_role')}"
    if held == value and c.get("lifecycle") in _SETTLED:
        return _already("type", "reviewed", where)
    item = review.ReviewItem("low_confidence", t["name"], c["name"], held, "")
    was = review.describe_column(c.get("semantic_type"), c.get("entity_role"))
    review._set_claim(c, item, value, was)
    # `_set_claim` signs as whoever last called `set_author`; sign this one as
    # the person who made the statement
    detail = c["provenance"].pop()["detail"]
    _sign(c, detail, by)
    return _result("type", "reviewed", where)


# ----------------------------------------------------------- verified queries --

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


def query(doc: dict, table: str, question: str, sql: str,
          by: str | None = None) -> dict[str, Any]:
    """Attach a question and the SQL that answers it to a table, as verified."""
    t = find_table(doc, table)
    if t is None:
        return refused("query", table, _unknown(doc, table))
    where, question, sql = t["name"], _clean(question), sql.strip().rstrip(";").rstrip()
    if not question or not sql:
        return refused("query", where, "both a question and its SQL are needed")
    dialect = document_dialect(doc)
    why, errors = _query_problem(doc, where, sql, dialect)
    if why:
        return {**refused("query", where, why), "findings": errors}
    node = cast(exp.Expression, sqlglot.parse_one(sql, read=dialect))
    held = ((t.get("knowledge") or {}).get("common_queries")) or []
    stored = _dialect_sql(node, dialect, sql)
    old = next((q for q in held if q["question"].casefold() == question.casefold()), None)
    if old and old.get("verified") and old["sql"] == stored:
        return _already("query", "reviewed", where)
    now = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
    entry = {"question": question, "sql": stored, "verified": True, "verified_by": by,
             "verified_at": now, "source": "human", "lifecycle": "reviewed"}
    _sign(entry, f"set: common_queries, replacing: {old['sql']}" if old
          else "set: common_queries", by)
    t["knowledge"] = {**(t.get("knowledge") or {}),
                      "common_queries": [*(q for q in held if q is not old), entry]}
    return _result("query", "reviewed", where)
