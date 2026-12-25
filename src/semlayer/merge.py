# SPDX-License-Identifier: FSL-1.1-ALv2
"""Fold a partial re-inference back into an existing layer.

`infer --only ord_hdr` profiles two tables and produces a layer covering two
tables. Without this module there is nothing to do with that file: the layer
you committed covers two hundred. An agent could splice the YAML by hand, and
the result would land in a pull request as a three-thousand-line diff in which
a dropped `lifecycle: certified` is invisible. The point of a primitive here is
a diff a human can actually read -- four lines when four things changed.

The rule is the one `drift.apply_drift` already follows, applied to content
instead of existence:

    CERTIFICATION PROTECTS CONTENT.  THE WAREHOUSE GOVERNS EXISTENCE.

so, per element:

  reviewed / certified   content is kept. A disagreeing re-inference is
                         recorded as a conflict, never written over the top.
  inferred               content is replaced by the new inference.
  absent from base       inserted.
  absent from incoming   the warehouse no longer has it -> `orphaned`, the
                         same transition a drop gets. Never deleted.

An inferred element can still hold a sentence somebody wrote: a usage note
does not make a table `reviewed`. So prose and knowledge have a second rule,
per field. Where provenance names the `field` a person, an agent or a document
authored, that field stands unless the new inference brings an author at least
as strong for the same field. A corrected handbook therefore replaces what the
old one said, and never what a person said.

Scope matters as much as the rule. The incoming document knows about the
tables it profiled and nothing else, so its silence about `cust_mstr` is not
evidence that `cust_mstr` is gone. Everything outside the scope is left
untouched -- which is what makes the diff small.

THE OTHER POLICY. All of that is `reinfer`, where the incoming document is an
inference. A copy of the layer that somebody edited is the opposite case: its
new content is worth having because a person or an agent signed it, and the
parts they did not sign are only as fresh as the day the copy was made. So
under `edit`:

  signed in incoming     replaces the base, whatever the base's lifecycle.
  differs, unsigned      the base is kept, and the report says so.
  signed since in base   the base is kept, unless incoming signed it too.
  absent from incoming   means nothing. Nothing is orphaned.
  lifecycle              only moves up.

Both policies walk the document in the same way; `edit` also reads the lists a
re-inference leaves alone (routing, hierarchies, proposals and the rest).
"""

from __future__ import annotations

import copy
import json
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

PROTECTED = ("reviewed", "certified")
POLICIES = ("reinfer", "edit")

# envelope fields a re-inference may replace on an unprotected element; `name`,
# lifecycle and anything a human set are not in this list
CONTENT_KEYS = ("description", "ai_context", "synonyms", "confidence", "provenance",
                "display_name", "semantic_type", "entity_role", "cardinality",
                "enum_values", "foreign_key", "aggregations", "pii",
                "canonical_entity", "temporal", "time_attribute", "paths",
                "sql_type", "table_type", "grain", "primary_key", "scd",
                "freshness", "knowledge", "source")


# fields that can be authored without the element being reviewed, together with
# every list under `knowledge`
PROSE_KEYS = ("description", "ai_context", "synonyms")
RANK = {"human": 3, "agent": 2, "docs": 1}


@dataclass
class MergeReport:
    """What the merge did, in the terms a reviewer checks."""

    scope: list[str] = field(default_factory=list)
    tables_added: list[str] = field(default_factory=list)
    tables_updated: list[str] = field(default_factory=list)
    columns_added: list[str] = field(default_factory=list)
    columns_updated: list[str] = field(default_factory=list)
    orphaned: list[str] = field(default_factory=list)
    protected: list[str] = field(default_factory=list)
    preserved: list[str] = field(default_factory=list)
    authored: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    relationships_added: list[str] = field(default_factory=list)
    metrics_added: list[str] = field(default_factory=list)
    descriptions_kept: list[str] = field(default_factory=list)
    # policy `edit` only
    objects_added: list[str] = field(default_factory=list)
    objects_updated: list[str] = field(default_factory=list)
    over_reviewed: list[str] = field(default_factory=list)
    both_edited: list[str] = field(default_factory=list)
    unsigned: list[str] = field(default_factory=list)
    newer_in_base: list[str] = field(default_factory=list)

    @property
    def touched(self) -> int:
        """How many elements actually moved — what a reviewer counts."""
        return (len(self.tables_added) + len(self.tables_updated)
                + len(self.columns_added) + len(self.columns_updated)
                + len(self.orphaned) + len(self.relationships_added)
                + len(self.metrics_added) + len(self.objects_added)
                + len(self.objects_updated))


def _protected(obj: dict) -> bool:
    return obj.get("lifecycle") in PROTECTED


def _note_conflict(obj: dict, detail: str, report: MergeReport, where: str) -> None:
    """Record disagreement on the object itself, so it travels with the layer."""
    entry = {"between": ["human", "llm"], "detail": detail}
    conflicts = obj.setdefault("conflicts", [])
    if entry not in conflicts:
        conflicts.append(entry)
    report.conflicts.append(where)


def _replace_content(base: dict, new: dict) -> bool:
    """Overwrite the inferable fields of `base` from `new`. True if anything moved."""
    changed = False
    for k in CONTENT_KEYS:
        if k in new and base.get(k) != new[k]:
            base[k] = new[k]
            changed = True
        elif k not in new and k in base and k not in ("name",):
            # the new inference asserts nothing here; leave what is there
            continue
    return changed


def _value(obj: dict, key: str) -> object:
    return obj.get(key) if key in PROSE_KEYS else (obj.get("knowledge") or {}).get(key)


def _ranks(obj: dict) -> dict[str, int]:
    """The strongest signal that authored each field this rule covers."""
    out: dict[str, int] = {}
    for p in obj.get("provenance") or []:
        key, rank = p.get("field"), RANK.get(p.get("signal"), 0)
        if key and rank and (key in PROSE_KEYS or key in (obj.get("knowledge") or {})):
            out[key] = max(rank, out.get(key, 0))
    return {key: rank for key, rank in out.items() if _value(obj, key)}


def _reauthored(base: dict, new: dict, key: str) -> bool:
    """Whether `new` brings an author for a field as strong as the one `base` has."""
    held = _ranks(base).get(key, 0)
    return bool(held) and _ranks(new).get(key, 0) >= held


def _hold_authored(base: dict, new: dict, fresh: dict, where: str,
                   report: MergeReport) -> dict:
    """A copy of `new` in which what somebody wrote in `base` stands.

    `fresh` is the incoming element as it arrived, before anything else was
    held back in `new`. The entry that names an author travels with the value
    it is about: without it the next merge would not know the field is held.
    """
    ranks = _ranks(base)
    if not ranks:
        return new
    new = dict(new)
    replaced = {key for key in ranks if _reauthored(base, fresh, key)}
    for key in sorted(ranks.keys() - replaced):
        if _value(new, key) not in (None, _value(base, key)):
            report.authored.append(f"{where} ({key})")
        if key in PROSE_KEYS:
            new[key] = base[key]
        elif "knowledge" in new:
            new["knowledge"] = {**new["knowledge"], key: base["knowledge"][key]}
    if "provenance" in new:
        def about(entries: list[dict] | None, keys: set[str]) -> list[dict]:
            return [p for p in entries or [] if p.get("field") in keys
                    and p.get("signal") in RANK]

        authors = [*about(base.get("provenance"), ranks.keys() - replaced),
                   *about(fresh.get("provenance"), replaced)]
        dropped = [*about(new["provenance"], set(ranks))]
        new["provenance"] = [*(p for p in new["provenance"] if p not in dropped), *authors]
    return new


# evidence that can only come from comparing two tables. A partial inference
# that never profiled the OTHER table cannot have it, so its silence -- or its
# replacement guess -- is not evidence of anything.
CROSS_TABLE_KEYS = ("foreign_key", "entity_role", "confidence", "provenance")
TABLE_CROSS_KEYS = ("table_type", "confidence", "provenance", "grain")


def _keeps_cross_table_evidence(base_c: dict, scope: set[str]) -> bool:
    """True if base holds an FK to a table this run did not look at.

    `infer --only ord_hdr` runs Link over one table. Every FK from it to a
    dimension outside the scope comes back missing, with `entity_role` demoted
    and the inclusion-dependency provenance dropped. Writing that over the top
    would quietly delete the join graph -- the exact silent corruption a diff
    is supposed to prevent, arriving through the diff instead.
    """
    fk = base_c.get("foreign_key")
    if not isinstance(fk, dict):
        return False
    ref = str(fk.get("references", ""))
    target = ref.split(".")[0] if ref else ""
    return bool(target) and target not in scope


def _same_evidence(base_c: dict, new_c: dict) -> bool:
    """Did the facts a description is written from stay the same?

    Describe reads a column's SQL type, its statistics and its neighbours.
    When type and statistics are unchanged, a fresh description carries no
    new information, only the model's variance: re-inferring messy_mart's
    ord_hdr after one column was dropped reworded 12 of the 13 columns that
    had not changed, and six of the rewrites lost a fact the old text had
    ("foreign key to chnl_dim", "no nulls"). So the old text stands.
    """
    return (base_c.get("sql_type") == new_c.get("sql_type")
            and base_c.get("cardinality") is not None          # statistics were measured
            and base_c.get("cardinality") == new_c.get("cardinality")
            and bool(base_c.get("description")) and bool(new_c.get("description")))


def _same_conclusion(base_c: dict, new_c: dict) -> bool:
    return (base_c.get("cardinality") is not None
            and base_c.get("cardinality") == new_c.get("cardinality")
            and base_c.get("sql_type") == new_c.get("sql_type")
            and base_c.get("semantic_type") == new_c.get("semantic_type")
            and base_c.get("entity_role") == new_c.get("entity_role")
            and bool(base_c.get("provenance")))


def _guess_over_fact(base_c: dict, new_c: dict) -> bool:
    old = base_c.get("enum_values") or []
    new = new_c.get("enum_values") or []
    return (bool(old) and bool(new) and old != new
            and any(e.get("decode_source") != "llm_guess" for e in old)
            and all(e.get("decode_source") == "llm_guess" for e in new))


def _hold_unchanged(base_c: dict, new_c: dict, where: str, report: MergeReport) -> dict:
    """What a re-inference of an unchanged column may not rewrite: a copy of new_c with it held."""
    new_c = dict(new_c)
    if (_same_evidence(base_c, new_c) and base_c["description"] != new_c["description"]
            and not _reauthored(base_c, new_c, "description")):
        _keep_prose(base_c, new_c, ("description",))
        report.descriptions_kept.append(where)
    if _same_conclusion(base_c, new_c):
        # identical type and role from identical evidence: the old reasoning
        # stands too, or every re-escalation rewords the provenance
        new_c["provenance"] = base_c.get("provenance", new_c.get("provenance"))
    if _guess_over_fact(base_c, new_c):
        # decodes that came from a dictionary join (or a human) are evidence
        # from a table this partial run did not read; a guess does not
        # replace them
        new_c["enum_values"] = base_c["enum_values"]
        report.preserved.append(f"{where} (enum decodes)")
    return new_c


def _keep_prose(base: dict, new: dict, keys: tuple[str, ...]) -> None:
    for k in keys:
        if base.get(k):
            new[k] = base[k]


def _reinfer_column(base_c: dict, new_c: dict, where: str, report: MergeReport,
                    scope: set[str]) -> None:
    if _protected(base_c):
        report.protected.append(where)
        if base_c.get("description") and new_c.get("description") \
                and base_c["description"] != new_c["description"]:
            _note_conflict(base_c, "re-inference disagrees with the reviewed "
                                   "description; reviewed content kept",
                           report, where)
        return
    new_c = _hold_authored(base_c, _hold_unchanged(base_c, new_c, where, report), new_c,
                           where, report)
    if _keeps_cross_table_evidence(base_c, scope):
        held = {k: base_c[k] for k in CROSS_TABLE_KEYS if k in base_c}
        _replace_content(base_c, new_c)
        base_c.update(held)                     # cross-table evidence stands
        report.preserved.append(where)
    else:
        _replace_content(base_c, new_c)


def _merge_columns(base_t: dict, new_t: dict, report: MergeReport,
                   scope: set[str], policy: str) -> None:
    base_cols = {c["name"]: c for c in base_t.get("columns", [])}
    new_cols = {c["name"]: c for c in new_t.get("columns", [])}
    tname = base_t["name"]

    for name, new_c in new_cols.items():
        where = f"{tname}.{name}"
        base_c = base_cols.get(name)
        if base_c is None:
            base_t.setdefault("columns", []).append(new_c)
            report.columns_added.append(where)
            continue
        before, was_protected = _snapshot(base_c), _protected(base_c)
        if policy == "edit":
            _edit_object(base_c, new_c, where, report)
        else:
            _reinfer_column(base_c, new_c, where, report, scope)
        # report what MOVED, not what was considered: the earlier version listed
        # eight columns it had restored to exactly their previous value
        if _snapshot(base_c) != before and (policy == "edit" or not was_protected):
            report.columns_updated.append(where)

    if policy == "edit":
        return                        # a copy may be partial; silence says nothing
    # in scope, the incoming document is authoritative about what exists
    for name, base_c in base_cols.items():
        if name in new_cols or base_c.get("lifecycle") == "orphaned":
            continue
        base_c["lifecycle"] = "orphaned"
        report.orphaned.append(f"{tname}.{name}")


def _key(rel: dict) -> tuple:
    f, t = rel.get("from", {}), rel.get("to", {})
    return (rel.get("name"), f.get("table"), tuple(f.get("columns", []) or []),
            t.get("table"), tuple(t.get("columns", []) or []))


def _merge_list(base_sl: dict, new_sl: dict, key: str, identity, scope: set[str],
                in_scope, out: list[str]) -> None:
    """Append in-scope items the base does not have. Never rewrites an existing one."""
    existing = {identity(x) for x in base_sl.get(key, []) or []}
    for item in new_sl.get(key, []) or []:
        if not in_scope(item, scope) or identity(item) in existing:
            continue
        base_sl.setdefault(key, []).append(item)
        out.append(str(identity(item)[0] or identity(item)))


def _reinfer_table(base_t: dict, new_t: dict, scope: set[str], report: MergeReport) -> None:
    """The table's own content; its columns are merged separately."""
    name = base_t["name"]
    blind = any(_keeps_cross_table_evidence(c, scope)
                for c in base_t.get("columns", []))
    # a table whose live columns are the same set is the same table: its
    # description and ai_context stand (a new or dropped column earns a
    # fresh one, since the prose may mention the column set)
    same_shape = ({c["name"] for c in base_t.get("columns", [])
                   if c.get("lifecycle") != "orphaned"}
                  == {c["name"] for c in new_t.get("columns", [])})
    fresh_t = new_t
    reworded = tuple(k for k in ("description", "ai_context")
                     if base_t.get(k) and new_t.get(k) and base_t[k] != new_t[k]
                     and k not in _ranks(base_t))
    if same_shape and not _protected(base_t) and reworded:
        new_t = dict(new_t)
        _keep_prose(base_t, new_t, reworded)
        report.descriptions_kept.append(name)
    if _protected(base_t):
        report.protected.append(name)
    else:
        new_t = _hold_authored(base_t, new_t, fresh_t, name, report)
        held = ({k: base_t[k] for k in TABLE_CROSS_KEYS if k in base_t}
                if blind else {})
        _replace_content(base_t, {k: v for k, v in new_t.items() if k != "columns"})
        # `table_type` is a count of outbound FKs; with the dimensions out
        # of scope that count is zero and a fact table reads as a dimension
        base_t.update(held)
        if blind:
            report.preserved.append(name)


# ------------------------------------------------------------ policy `edit` --

# what the engine measured, or how the object is addressed: no signature on an
# object is about these
_NOT_EDITED = ("name", "columns", "lifecycle", "provenance", "conflicts", "confidence",
               "generated_by", "sql_type", "cardinality", "source", "freshness")
# a statement about what a column is settles all of these together
_CLAIM = ("semantic_type", "entity_role", "foreign_key", "aggregations", "pii", "table_type",
          "confidence")
# drift detection rewrites these on a reviewed object, so an old signature
# does not vouch for the copy's value
_DEMOTED_BY_DRIFT = ("routing", "consistency")
# a verdict can remove one of these, and the signature is all that says so
_REMOVABLE = ("aggregations", "pii", "enum_values", "filter")
# lists several people add to: two sets of additions are both kept
_SHARED_LISTS = ("synonyms", "usage_notes", "required_filters", "access_filters",
                 "common_queries", "use", "avoid")
_LIFECYCLE_RANK = {"inferred": 0, "reviewed": 1, "certified": 2, "deprecated": 3}


def fields_of(obj: dict) -> dict[str, Any]:
    """An object's fields, those under `knowledge` named `knowledge.usage_notes` and so on."""
    out = {k: v for k, v in obj.items() if k != "knowledge"}
    out.update({f"knowledge.{k}": v for k, v in (obj.get("knowledge") or {}).items()})
    return out


def _put(obj: dict, name: str, value: Any) -> None:
    head, _, key = name.rpartition(".")
    if head:
        obj.setdefault(head, {})[key] = copy.deepcopy(value)
    else:
        obj[key] = copy.deepcopy(value)


class _Signatures:
    """Who signed what on two versions of one object, and which side signed it since."""

    def __init__(self, base: dict, new: dict) -> None:
        old, incoming = self._authors(base), self._authors(new)
        self.fresh = self._beyond(incoming, old)       # signed in the copy
        self.base_fresh = self._beyond(old, incoming)  # signed in the base since
        # an entry that names no field is a verdict on a reviewed object. On an
        # inferred one it is history, and vouches for nothing in particular
        self.held = [p for p in incoming if p.get("field") or _protected(base)]

    @staticmethod
    def _authors(obj: dict) -> list[dict]:
        return [p for p in obj.get("provenance") or [] if p.get("signal") in ("human", "agent")]

    @staticmethod
    def _beyond(some: list[dict], others: list[dict]) -> list[dict]:
        """`some` without `others`, counting repeats: two notes in a day sign alike."""
        spent, out = Counter(_snapshot(p) for p in others), []
        for p in some:
            if spent[_snapshot(p)]:
                spent[_snapshot(p)] -= 1
            else:
                out.append(p)
        return out

    @staticmethod
    def cover(entries: list[dict], key: str) -> bool:
        """Whether any of the entries is about this field."""
        return any(p.get("field") in (None, key) or (p["field"] in _CLAIM and key in _CLAIM)
                   for p in entries)

    def ruling(self, key: str) -> str:
        """What to do about a field the two versions disagree on."""
        newer = self.cover(self.base_fresh, key)
        if self.cover(self.fresh, key):
            return "both" if newer else "take"
        if newer:
            return "newer"
        held = self.cover(self.held, key) and key not in _DEMOTED_BY_DRIFT
        return "take" if held else "unsigned"


def _identity(item: Any) -> str:
    """What makes a list entry the same entry: its expression, question or table."""
    if isinstance(item, dict):
        item = next((item[k] for k in ("expr", "question", "table") if k in item), item)
    return _snapshot(item)


def _both(new: list, base: list) -> list:
    known = {_identity(x) for x in new}
    return [*new, *(x for x in base if _identity(x) not in known)]


def _was_removed(key: str, base: dict, new: dict) -> bool:
    """Whether the copy's silence about a signed field is a decision.

    Only where the rest of the copy says so. The base may simply have learned
    something since, and an old verdict is no reason to forget it.
    """
    if key == "aggregations":
        return new.get("entity_role", "measure") != "measure"
    if key == "pii":
        return "semantic_type" in new and not str(new["semantic_type"]).startswith("pii_")
    if key == "enum_values":
        return all(e.get("decode_source") == "llm_guess" for e in base[key])
    return "type" in new                       # a metric, which is never partial


def _states_claim(new: dict) -> bool:
    """False for a partial table or column that says nothing about what it is."""
    return (not ("sql_type" in new or "columns" in new)
            or any(k in new for k in ("semantic_type", "entity_role", "table_type")))


def _take_fields(base: dict, new: dict, signed: _Signatures, where: str,
                 report: MergeReport) -> None:
    """Every field the two versions disagree on, ruled on one at a time."""
    held = fields_of(base)
    for name, value in fields_of(new).items():
        key = name.rpartition(".")[2]
        if name in _NOT_EDITED or _snapshot(held.get(name)) == _snapshot(value):
            continue
        ruling, at = signed.ruling(key), f"{where} ({key})"
        if ruling == "unsigned":
            report.unsigned.append(at)
            continue
        if ruling == "newer":
            report.newer_in_base.append(at)
            continue
        if ruling == "both":
            report.both_edited.append(at)
            if key in _SHARED_LISTS:
                value = _both(value, held.get(name) or [])
        if _protected(base):
            report.over_reviewed.append(at)
        _put(base, name, value)


def _drop_removed(base: dict, new: dict, signed: _Signatures, where: str,
                  report: MergeReport) -> None:
    """What a verdict in the copy took away: a rejected decode, a sum over what is now a key."""
    for key in _REMOVABLE:
        if (key in base and key not in new and signed.cover(signed.fresh, key)
                and _was_removed(key, base, new)):
            del base[key]
            if _protected(base):
                report.over_reviewed.append(f"{where} ({key})")
    if signed.cover(signed.fresh, "confidence") and _states_claim(new):
        base.pop("confidence", None)
        if "confidence" in new:
            base["confidence"] = new["confidence"]


def _raise_lifecycle(base: dict, new: dict, signed: _Signatures, where: str,
                     report: MergeReport) -> None:
    """Upward only. `orphaned` is the warehouse's to say, so it is neither taken nor undone."""
    to, now = new.get("lifecycle", "inferred"), base.get("lifecycle", "inferred")
    if to not in _LIFECYCLE_RANK or now not in _LIFECYCLE_RANK \
            or _LIFECYCLE_RANK[to] <= _LIFECYCLE_RANK[now]:
        return
    held = fields_of(base)
    same = all(_snapshot(held.get(k)) == _snapshot(v) for k, v in fields_of(new).items()
               if k not in _NOT_EDITED)
    if signed.fresh or same:
        base["lifecycle"] = to
    else:
        # the copy vouches for words the base does not have
        report.unsigned.append(f"{where} (lifecycle)")


def _edit_object(base: dict, new: dict, where: str, report: MergeReport) -> None:
    """Fold one object of an edited copy into the base: what was signed, and its signature."""
    signed = _Signatures(base, new)
    _take_fields(base, new, signed, where, report)
    _drop_removed(base, new, signed, where, report)
    _raise_lifecycle(base, new, signed, where, report)
    if not signed.fresh:
        return
    entries = base.get("provenance") or []
    if signed.cover(signed.fresh, "foreign_key"):
        # the engine's open question about this key was answered in the copy
        kept = new.get("provenance") or []
        entries = [p for p in entries if "REVIEW-QUEUED" not in p.get("detail", "") or p in kept]
    base["provenance"] = [*entries, *copy.deepcopy(signed.fresh)]


def _edit_list(base: dict, new: dict, key: str, ident: Callable[[dict], str],
               label: str, report: MergeReport) -> list[str]:
    """One list of named objects. Returns the names it added."""
    index = {ident(x): x for x in base.get(key) or []}
    added = []
    for item in new.get(key) or []:
        held, where = index.get(ident(item)), f"{label}{ident(item)}"
        if held is None:
            base.setdefault(key, []).append(copy.deepcopy(item))
            added.append(ident(item))
            continue
        before = _snapshot(held)
        _edit_object(held, item, where, report)
        if _snapshot(held) != before:
            report.objects_updated.append(where)
    return added


def _edit_proposals(base_sl: dict, new_sl: dict, report: MergeReport) -> None:
    """New proposals, and decisions on ones the base still has pending."""
    index = {p["id"]: p for p in base_sl.get("proposals") or []}
    for p in new_sl.get("proposals") or []:
        held, where = index.get(p["id"]), f"proposals/{p['id']}"
        if held is None:
            base_sl.setdefault("proposals", []).append(copy.deepcopy(p))
            report.objects_added.append(where)
        elif held["status"] == "pending" and p["status"] != "pending":
            held.update(copy.deepcopy(p))
            report.objects_updated.append(where)
        elif p["status"] not in ("pending", held["status"]):
            report.newer_in_base.append(f"{where} (status)")


def _edit_unsigned(base: dict, new: dict, keys: tuple[str, ...], where: str,
                   report: MergeReport) -> None:
    """Fields of the document itself, which have nowhere to put a signature: gaps are filled."""
    for key in keys:
        if not new.get(key) or _snapshot(base.get(key)) == _snapshot(new[key]):
            continue
        if base.get(key):
            report.unsigned.append(f"{where} ({key})")
        else:
            base[key] = copy.deepcopy(new[key])
            report.objects_added.append(f"{where} ({key})")


def _version(sl: dict) -> list[int]:
    parts = str(sl.get("spec_version", "")).split(".")
    return [int(p) for p in parts] if all(p.isdigit() for p in parts) else []


def _edit_lists(base_sl: dict, new_sl: dict, scope: set[str] | None,
                report: MergeReport) -> None:
    """Everything an edited copy holds besides its tables."""
    def name(o: dict) -> str:
        return str(o["name"])

    edges = [r for r in new_sl.get("relationships") or []
             if scope is None or {r["from"]["table"], r["to"]["table"]} & scope]
    report.relationships_added += _edit_list(
        base_sl, {"relationships": edges}, "relationships", name, "relationships/", report)
    report.metrics_added += _edit_list(base_sl, new_sl, "metrics", name, "metrics/", report)
    rk, new_rk = base_sl.get("repo_knowledge") or {}, new_sl.get("repo_knowledge") or {}
    for base, new, key, ident, label in (
            (base_sl, new_sl, "hierarchies", name, "hierarchies/"),
            (base_sl, new_sl, "aggregate_tables", lambda o: str(o["table"]), "aggregate_tables/"),
            # an intent is matched as the annotate verbs match it
            (rk, new_rk, "routing", lambda o: str(o["intent"]).casefold(), "routing: "),
            (rk, new_rk, "domains", name, "domains/")):
        added = _edit_list(base, new, key, ident, label, report)
        report.objects_added += [f"{label}{n}" for n in added]
    _edit_unsigned(rk, new_rk, ("conventions",), "repo_knowledge", report)
    if rk:
        base_sl["repo_knowledge"] = rk
    _edit_unsigned(base_sl, new_sl, ("description", "ai_context", "calendar"),
                   "semantic_layer", report)
    _edit_proposals(base_sl, new_sl, report)
    notes = [_snapshot(n) for n in base_sl.get("review_notes") or []]
    for n in new_sl.get("review_notes") or []:
        if _snapshot(n) not in notes:
            base_sl.setdefault("review_notes", []).append(copy.deepcopy(n))
            report.objects_added.append(f"review_notes/{n['question']}")
    if report.touched and _version(new_sl) > _version(base_sl):
        base_sl["spec_version"] = new_sl["spec_version"]      # the fields taken may need it


def merge_layer(base: dict, incoming: dict, scope: set[str] | None = None,
                policy: str = "reinfer") -> MergeReport:
    """Merge `incoming` into `base` in place. Returns what changed.

    `scope` is the set of table names the incoming document is authoritative
    about; it defaults to the tables the incoming document actually contains.
    Anything outside it is not read and not touched.

    `policy` says what `incoming` is: `reinfer` for a fresh inference, `edit`
    for a copy of the layer that somebody changed. The module docstring has
    the rules of each.
    """
    if policy not in POLICIES:
        raise ValueError(f"unknown merge policy {policy!r}; one of {', '.join(POLICIES)}")
    base_sl, new_sl = base["semantic_layer"], incoming["semantic_layer"]
    new_tables = {t["name"]: t for t in new_sl.get("tables", [])}
    everything = not scope
    scope = set(scope) if scope else set(new_tables)
    report = MergeReport(scope=sorted(scope))

    base_tables = {t["name"]: t for t in base_sl.get("tables", [])}
    for name in sorted(scope):
        new_t = new_tables.get(name)
        if new_t is None:
            continue                      # asked for, not profiled: say nothing
        base_t = base_tables.get(name)
        if base_t is None:
            base_sl.setdefault("tables", []).append(new_t)
            report.tables_added.append(name)
            continue
        before = _snapshot(base_t)
        if policy == "edit":
            _edit_object(base_t, new_t, name, report)
        else:
            _reinfer_table(base_t, new_t, scope, report)
        _merge_columns(base_t, new_t, report, scope, policy)
        if _snapshot(base_t) != before:
            report.tables_updated.append(name)

    if policy == "edit":
        _edit_lists(base_sl, new_sl, None if everything else scope, report)
        return report

    def rel_in_scope(r, sc):
        return r.get("from", {}).get("table") in sc or r.get("to", {}).get("table") in sc

    _merge_list(base_sl, new_sl, "relationships", _key, scope, rel_in_scope,
                report.relationships_added)
    _merge_list(base_sl, new_sl, "metrics", lambda m: (m.get("name"),), scope,
                lambda m, sc: True, report.metrics_added)
    return report


def _snapshot(obj: object) -> str:
    return json.dumps(obj, sort_keys=True, default=str)


def render_report(r: MergeReport) -> str:
    """The changeset a reviewer reads before opening the diff."""
    quiet = (r.touched, r.protected, r.authored, r.unsigned, r.newer_in_base)
    if not any(quiet):
        return "merge: nothing changed"
    out = [f"# Merge report ({len(r.scope)} table(s) in scope)"]
    for label, items in (("Tables added", r.tables_added),
                         ("Tables updated", r.tables_updated),
                         ("Columns added", r.columns_added),
                         ("Columns updated", r.columns_updated),
                         ("Orphaned (gone from the warehouse)", r.orphaned),
                         ("Relationships added", r.relationships_added),
                         ("Metrics added", r.metrics_added),
                         ("Other objects added", r.objects_added),
                         ("Other objects updated", r.objects_updated),
                         ("Replaced on a reviewed or certified object", r.over_reviewed),
                         ("Edited on both sides (incoming taken; lists hold both)",
                          r.both_edited),
                         ("Not taken: differs, and nobody signed it", r.unsigned),
                         ("Not taken: edited in the base since the copy was made",
                          r.newer_in_base),
                         ("Protected (reviewed/certified, content kept)", r.protected),
                         ("Preserved (authored)", r.authored),
                         ("Kept (FK evidence from tables outside the scope)", r.preserved),
                         ("Descriptions kept (type and statistics unchanged)",
                          r.descriptions_kept),
                         ("CONFLICTS (recorded, not resolved)", r.conflicts)):
        if items:
            out.append(f"\n## {label}")
            out += [f"- {x}" for x in items]
    return "\n".join(out)
