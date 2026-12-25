# SPDX-License-Identifier: FSL-1.1-ALv2
"""Score a draft (inferred) semantic layer against a gold layer.

Joins objects on table.column names. Reports semantic-type accuracy and
macro-F1 (per-type breakdown), entity-role accuracy, PK precision/recall,
table_type accuracy, and aggregations (whether a measure sums).
All eval gates in targets.yaml read from this output shape.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field


@dataclass
class Score:
    """Aggregate accuracy/F1/PK metrics from one draft-vs-gold comparison."""

    n_columns: int = 0
    type_accuracy: float = 0.0
    type_macro_f1: float = 0.0
    per_type: dict = field(default_factory=dict)
    role_accuracy: float = 0.0
    # Lenient role accuracy credits primary_key/unique_key/natural_key
    # confusions as adjacent. That was reasonable while nothing emitted
    # natural_key -- it avoided punishing an unavoidable confusion -- but it
    # also means the work that made the engine emit it is invisible: 25 of 25
    # correct natural keys on tpcds_clean moved role_accuracy by +0.009.
    # Reported alongside rather than replacing it, so no published number
    # moves.
    role_accuracy_strict: float = 0.0
    pk_precision: float = 0.0
    pk_recall: float = 0.0
    mismatches: list = field(default_factory=list)
    # table_type was unscored until 2026-10-11 and only ever computed by
    # fixtures/coverage_audit.py, so a classifier sitting at 0.65 corpus-wide
    # never showed up in any gate.
    n_tables: int = 0
    table_type_accuracy: float = 0.0
    # Reported directionally because the two directions are NOT equally
    # costly, and one number hides that. A dimension called a fact produces
    # spurious metrics, which land in the review queue where a human rejects
    # them: visible and cheap. A fact called a dimension produces NOTHING and
    # silently drops the table out of aggregate reconciliation -- the
    # mechanism that recovers an undocumented filter -- with no wrong answer
    # to notice. An error you can see is worth several you cannot.
    dim_called_fact: int = 0
    fact_called_dim: int = 0
    table_type_confusions: list = field(default_factory=list)
    # `aggregations` went unscored until 2026-12-25, which is how the engine
    # summed a price per unit while EVERY gold recorded that column as
    # avg/min/max. The criterion was written down and never compared, so the
    # bug reached a user as a metric called `total_unit_price`.
    #
    # `default` is the gate and `allowed` is only reported, because the golds
    # agree on the first and not the second: of the 15 non-additive gold
    # columns, 6 omit `sum` from `allowed` (messy_mart, collision_heavy) and 9
    # keep it (tpcds_clean, multi_tenant, self_ref), while the engine lists
    # `count` for additive measures where most golds do not. Scoring `allowed`
    # strictly would measure which fixture was run.
    n_measures: int = 0
    agg_default_accuracy: float = 0.0
    additivity_accuracy: float = 0.0
    # Directional for the same reason table_type is, and the asymmetry is
    # sharper here. A rate called additive mints a metric that returns a
    # confidently wrong number nobody can see is wrong -- the reported bug. An
    # additive column called a rate merely loses a metric, which someone
    # notices is missing.
    rate_called_additive: int = 0
    additive_called_rate: int = 0
    agg_default_confusions: list = field(default_factory=list)
    agg_allowed_convention_only: int = 0
    # Neither a right answer nor a wrong one: the draft gave this measure no
    # aggregations block at all, so it mints no metric either way.
    unclassified_measures: int = 0
    agg_allowed_exact: float = 0.0


def _columns(doc: dict) -> dict[str, dict]:
    out = {}
    for t in doc["semantic_layer"]["tables"]:
        for c in t.get("columns", []):
            out[f"{t['name']}.{c['name']}"] = c
    return out


def _pks(doc: dict) -> set[str]:
    out = set()
    for t in doc["semantic_layer"]["tables"]:
        for col in t.get("primary_key", []) or []:
            out.add(f"{t['name']}.{col}")
    return out


# Types the rule tier can't distinguish without richer context; scored as
# acceptable matches (reported separately so the LLM tier's lift is visible).
_ACCEPTABLE = {
    ("code", "enum"), ("enum", "code"),
    ("code", "status_code"), ("status_code", "code"),
    ("enum", "status_code"), ("status_code", "enum"),
    ("name", "pii_name"), ("pii_name", "name"),
    ("timestamp_event", "date"), ("date", "timestamp_event"),
    ("quantity", "identifier"),  # int fallback on undeclared fk cols — penalized in role, not type
}


def _score_table_types(draft: dict, gold: dict, s: Score) -> None:
    """Score table_type, and count the two confusion directions separately."""
    d = {t["name"]: t.get("table_type") for t in draft["semantic_layer"]["tables"]}
    g = {t["name"]: t.get("table_type") for t in gold["semantic_layer"]["tables"]}
    shared = [n for n in g if n in d]
    s.n_tables = len(shared)
    if not shared:
        return
    ok = 0
    for n in shared:
        if d[n] == g[n]:
            ok += 1
            continue
        s.table_type_confusions.append((n, d[n], g[n]))
        if g[n] == "dimension" and d[n] == "fact":
            s.dim_called_fact += 1
        elif g[n] == "fact" and d[n] == "dimension":
            s.fact_called_dim += 1
    s.table_type_accuracy = ok / len(shared)


# The two aggregations whose presence in `allowed` is a notation difference
# rather than a disagreement about the column: `sum` on a non-additive measure
# (the gold fixtures are split 6/9 on whether to list it) and `count` on an
# additive one (the engine lists it, most golds do not).
_CONVENTION_AGGS = frozenset({"sum", "count"})


def _additive(agg: dict | None) -> bool:
    """Whether this column's own default says it adds up."""
    if not agg:
        return False
    return agg.get("default") == "sum"


def _score_aggregations(joined: list, s: Score) -> None:
    """Score `aggregations`, the field that decides whether a column sums.

    Joined on columns the GOLD gives an `aggregations` block. A draft that
    omits the block entirely is scored as wrong rather than skipped: failing
    to classify a measure is a failure, and skipping it would restore exactly
    the blindness this function exists to remove.
    """
    measures = [(k, d, g) for k, d, g in joined if g.get("aggregations")]
    s.n_measures = len(measures)
    if not measures:
        return

    default_ok = additivity_ok = allowed_ok = 0
    for key, d, g in measures:
        da, ga = d.get("aggregations"), g["aggregations"]
        gd = ga.get("default")

        # An absent block is never agreement. `_additive(None)` is False, so a
        # draft that classified nothing at all would otherwise AGREE with every
        # non-additive gold and score 1.000 on additivity -- the same blindness
        # in a new place. Counted apart from the two confusion directions
        # because it is neither: an unclassified measure mints no metric, so it
        # produces no wrong number and no right one.
        if not da:
            s.unclassified_measures += 1
            s.agg_default_confusions.append((key, None, gd))
            continue

        dd = da.get("default")
        if dd == gd:
            default_ok += 1
        else:
            s.agg_default_confusions.append((key, dd, gd))

        d_add, g_add = _additive(da), _additive(ga)
        if d_add == g_add:
            additivity_ok += 1
        elif d_add:
            s.rate_called_additive += 1
        else:
            s.additive_called_rate += 1

        d_allow, g_allow = set(da.get("allowed") or []), set(ga.get("allowed") or [])
        if d_allow == g_allow:
            allowed_ok += 1
        elif dd == gd and (d_allow ^ g_allow) <= _CONVENTION_AGGS:
            s.agg_allowed_convention_only += 1

    s.agg_default_accuracy = default_ok / len(measures)
    s.additivity_accuracy = additivity_ok / len(measures)
    s.agg_allowed_exact = allowed_ok / len(measures)


def score_types(draft: dict, gold: dict, lenient: bool = True) -> Score:
    """Join draft and gold columns by table.column and compute type/role/PK metrics."""
    d_cols, g_cols = _columns(draft), _columns(gold)
    joined = [(k, d_cols[k], g_cols[k]) for k in g_cols if k in d_cols]

    s = Score(n_columns=len(joined))
    if not joined:
        return s

    tp: dict[str, int] = defaultdict(int)
    fp: dict[str, int] = defaultdict(int)
    fn: dict[str, int] = defaultdict(int)
    correct = role_correct = role_exact = 0

    for key, d, g in joined:
        dt, gt = d.get("semantic_type", "unknown"), g.get("semantic_type", "unknown")
        ok = dt == gt or (lenient and (dt, gt) in _ACCEPTABLE)
        if ok:
            correct += 1
            tp[gt] += 1
        else:
            fp[dt] += 1
            fn[gt] += 1
            s.mismatches.append((key, dt, gt))
        dr, gr = d.get("entity_role"), g.get("entity_role")
        # unique_key/natural_key vs primary_key confusions are role-adjacent
        adjacent = {
            frozenset({"primary_key", "unique_key"}),
            frozenset({"unique_key", "natural_key"}),
        }
        if dr == gr:
            role_correct += 1
            role_exact += 1
        elif dr and gr and frozenset({dr, gr}) in adjacent:
            role_correct += 1

    s.type_accuracy = correct / len(joined)
    s.role_accuracy = role_correct / len(joined)
    s.role_accuracy_strict = role_exact / len(joined)
    _score_table_types(draft, gold, s)
    _score_aggregations(joined, s)

    f1s = []
    for typ in set(list(tp) + list(fp) + list(fn)):
        p = tp[typ] / (tp[typ] + fp[typ]) if tp[typ] + fp[typ] else 0.0
        r = tp[typ] / (tp[typ] + fn[typ]) if tp[typ] + fn[typ] else 0.0
        f1 = 2 * p * r / (p + r) if p + r else 0.0
        support = tp[typ] + fn[typ]
        s.per_type[typ] = {"precision": p, "recall": r, "f1": f1, "support": support}
        if support > 0:
            f1s.append(f1)
    s.type_macro_f1 = sum(f1s) / len(f1s) if f1s else 0.0

    d_pk, g_pk = _pks(draft), _pks(gold)
    if d_pk:
        s.pk_precision = len(d_pk & g_pk) / len(d_pk)
    if g_pk:
        s.pk_recall = len(d_pk & g_pk) / len(g_pk)
    return s
