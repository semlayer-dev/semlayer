# SPDX-License-Identifier: FSL-1.1-ALv2
"""What changed between two layers, said by object and not by line.

A text diff of a layer is correct and unreadable. Reordering the tables is
three thousand lines; a certification that went missing is one, in the middle
of them, under a column whose name scrolled off the top. A reviewer needs the
second and not the first, so this module matches the objects of the two
documents by name and compares them field by field.

The order of the result is the order it should be read in: first every
lifecycle that moved, because consumers trust an object by its lifecycle; then
anything that changed on an object somebody had reviewed or certified; then
the rest. The order of tables, columns and other named objects in the file is
not a difference.

Keys beginning `_private` are how a session marks one person's annotations on
a layer in memory (see `overlay`). They are not part of a layer and are
ignored.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

from semlayer.merge import PROTECTED, fields_of


@dataclass(frozen=True)
class Change:
    """One difference. `field` is None when the whole object was added or removed."""

    where: str
    field: str | None
    old: Any
    new: Any
    kind: str                       # added | removed | changed | lifecycle
    protected: bool = False         # the object is reviewed or certified on either side

    def as_dict(self) -> dict[str, Any]:
        """The change for `--json`."""
        return asdict(self)


# ---------------------------------------------------------------- comparing --

def _clean(value: Any) -> Any:
    """A value without private markers, absent fields spelled one way."""
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()
                if v is not None and not str(k).startswith("_private")}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def _same(a: Any, b: Any) -> bool:
    # as text, because `1 == True` in Python and an enum value of 1 is not TRUE
    return a is b or json.dumps(a, sort_keys=True, default=str) == json.dumps(
        b, sort_keys=True, default=str)


def _settled(obj: dict) -> bool:
    """Whether the object, or a column of it, is reviewed or certified."""
    return any(o.get("lifecycle") in PROTECTED for o in [obj, *(obj.get("columns") or [])])


def _by_key(objs: list[dict] | None, ident: Callable[[dict], str]) -> dict[str, dict]:
    """Objects by identity. A repeated one is numbered, so that neither hides the other."""
    out: dict[str, dict] = {}
    for o in objs or []:
        key, n = ident(o), 2
        while key in out:
            key, n = f"{ident(o)}#{n}", n + 1
        out[key] = o
    return out


def _compare_object(where: str, old: dict, new: dict, skip: tuple[str, ...] = ()) -> list[Change]:
    protected = old.get("lifecycle") in PROTECTED or new.get("lifecycle") in PROTECTED
    out = []
    # an absent lifecycle is `inferred`; writing it down changes nothing
    was, now = old.get("lifecycle", "inferred"), new.get("lifecycle", "inferred")
    if was != now:
        out.append(Change(where, "lifecycle", was, now, "lifecycle", protected))
    before, after = fields_of(old), fields_of(new)
    for name in dict.fromkeys([*before, *after]):
        if name == "lifecycle" or name in skip or _same(before.get(name), after.get(name)):
            continue
        kind = ("added" if name not in before else
                "removed" if name not in after else "changed")
        out.append(Change(where, name, before.get(name), after.get(name), kind, protected))
    return out


def _compare_list(prefix: str, old: list[dict] | None, new: list[dict] | None,
                  ident: Callable[[dict], str]) -> list[Change]:
    """Two lists of named objects. Columns are compared as objects of their own."""
    before, after = _by_key(old, ident), _by_key(new, ident)
    out = []
    for key in dict.fromkeys([*before, *after]):
        where = f"{prefix}{key}"
        if key not in before:
            out.append(Change(where, None, None, after[key], "added", _settled(after[key])))
        elif key not in after:
            out.append(Change(where, None, before[key], None, "removed", _settled(before[key])))
        else:
            a, b = before[key], after[key]
            out += _compare_object(where, a, b, skip=("columns",))
            out += _compare_list(f"{where}.", a.get("columns"), b.get("columns"), _named("name"))
    return out


def _named(key: str) -> Callable[[dict], str]:
    return lambda o: str(o.get(key, "?"))


# list, prefix, what names an entry
_LISTS = (("tables", "", "name"),
          ("relationships", "relationships/", "name"),
          ("metrics", "metrics/", "name"),
          ("hierarchies", "hierarchies/", "name"),
          ("aggregate_tables", "aggregate_tables/", "table"),
          ("proposals", "proposals/", "id"))
_KNOWLEDGE_LISTS = (("routing", "routing: ", "intent"), ("domains", "domains/", "name"))


def _note_key(n: dict) -> str:
    """Notes have no name, and a question can have several."""
    return " ".join(str(n[k]) for k in ("question", "date", "by") if n.get(k))


def _notes(old: list[dict], new: list[dict]) -> list[Change]:
    """Notes are written once and not edited, so one is there or it is not."""
    def beyond(some: list[dict], others: list[dict]) -> list[dict]:
        return [n for n in some if not any(_same(n, o) for o in others)]

    return ([Change(f"review_notes/{_note_key(n)}", None, n, None, "removed")
             for n in beyond(old, new)]
            + [Change(f"review_notes/{_note_key(n)}", None, None, n, "added")
               for n in beyond(new, old)])


def _reading_order(c: Change) -> int:
    return 0 if c.kind == "lifecycle" else 1 if c.protected else 2


def diff_layers(a: dict, b: dict) -> list[Change]:
    """Every difference between two layer documents, in the order to read them.

    Neither document is changed. `where` names an object as the annotate and
    promote commands do: `orders`, `orders.amt`, `metrics/revenue`,
    `routing: daily sales`; fields of the document itself are on
    `semantic_layer`.
    """
    old, new = _clean(a["semantic_layer"]), _clean(b["semantic_layer"])
    out = []
    for key, prefix, ident in _LISTS:
        out += _compare_list(prefix, old.get(key), new.get(key), _named(ident))
    rk, new_rk = old.get("repo_knowledge") or {}, new.get("repo_knowledge") or {}
    for key, prefix, ident in _KNOWLEDGE_LISTS:
        out += _compare_list(prefix, rk.get(key), new_rk.get(key), _named(ident))
    out += _compare_object("repo_knowledge", rk, new_rk,
                           skip=tuple(key for key, _, _ in _KNOWLEDGE_LISTS))
    out += _notes(old.get("review_notes") or [], new.get("review_notes") or [])
    out += _compare_object("semantic_layer", old, new, skip=(
        "repo_knowledge", "review_notes", *(key for key, _, _ in _LISTS)))
    return sorted(out, key=_reading_order)


# ---------------------------------------------------------------- rendering --

_WIDTH = 160


def _text(value: Any) -> str:
    if isinstance(value, dict) and "signal" in value:       # provenance, as `--decisions` has it
        who = " ".join(str(value[k]) for k in ("signal", "by", "date") if value.get(k))
        about = f" ({value['field']})" if value.get("field") else ""
        return f"{who}{about}: {value.get('detail', '')}"
    return json.dumps(value, ensure_ascii=False, default=str)


def _cut(text: str, start: int = 0) -> str:
    """At most a line of `text`, from a little before `start`."""
    start = max(0, start - 40) if len(text) > _WIDTH else 0
    end = start + _WIDTH
    return f"{'...' if start else ''}{text[start:end]}{'...' if end < len(text) else ''}"


def _values(old: Any, new: Any) -> list[str]:
    """`- old` and `+ new`, cut where they part; for lists, the entries that differ."""
    if isinstance(old or [], list) and isinstance(new or [], list):
        was, now = [_text(x) for x in old or []], [_text(x) for x in new or []]
        # counted, because two notes signed on one day leave identical entries
        gone = list((Counter(was) - Counter(now)).elements())
        came = list((Counter(now) - Counter(was)).elements())
        if not gone and not came:                       # the same entries, reordered
            return [f"  - {_cut(_text(old))}", f"  + {_cut(_text(new))}"]
        return [*(f"  - {_cut(x)}" for x in gone), *(f"  + {_cut(x)}" for x in came)]
    a, b = _text(old), _text(new)
    part = next((i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y),
                min(len(a), len(b)))
    lines = [] if old is None else [f"  - {_cut(a, 0 if new is None else part)}"]
    return lines if new is None else [*lines, f"  + {_cut(b, 0 if old is None else part)}"]


def _line(c: Change) -> list[str]:
    if c.kind == "lifecycle":
        return [f"- {c.where}: {c.old} -> {c.new}"]
    if c.field is None:
        obj = c.new if c.kind == "added" else c.old
        state = f" ({obj['lifecycle']})" if obj.get("lifecycle") else ""
        return [f"- {c.where}: {c.kind}{state}"]
    return [f"- {c.where} {c.field}: {c.kind}", *_values(c.old, c.new)]


def render(changes: list[Change], a: str = "a", b: str = "b") -> str:
    """The differences as text, under the headings they should be read in."""
    if not changes:
        return "no differences"
    n = len(changes)
    out = [f"# {a} -> {b}: {n} difference{'s' if n > 1 else ''}"]
    for rank, label in enumerate(("Lifecycle", "On reviewed or certified objects",
                                  "Everything else")):
        group = [c for c in changes if _reading_order(c) == rank]
        if group:
            out.append(f"\n## {label}")
            out += [line for c in group for line in _line(c)]
    return "\n".join(out)
