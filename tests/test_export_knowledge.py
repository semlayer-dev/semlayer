# SPDX-License-Identifier: FSL-1.1-ALv2
"""What a table's knowledge block becomes once it leaves the document.

Three exits: the dbt export, `table_detail`, and the rendered context. A rule
that is dropped on the way out of any of them is a rule nobody applies.
"""

from __future__ import annotations

import pathlib

import pytest
import yaml

from semlayer.cq.answer import _compact_table, _table_header
from semlayer.export.dbt import export_dbt
from semlayer.mcp_server import get_table

GOLDS = sorted((pathlib.Path(__file__).resolve().parents[1] / "fixtures" / "golds").glob("*.yaml"))
KNOWLEDGE_KEYS = {"usage_notes", "required_filters", "verified_queries"}
NOT_X = {"expr": "sts <> 'X'", "enforcement": "required"}


def _doc(knowledge: dict | None = None, metrics: list[dict] | None = None,
         warehouse: str = "duckdb:memory", items: dict | None = None) -> dict:
    orders: dict = {
        "name": "orders", "table_type": "fact", "description": "Orders.",
        "primary_key": ["id"],
        "columns": [
            {"name": "id", "sql_type": "INTEGER", "entity_role": "primary_key"},
            {"name": "amt", "sql_type": "DOUBLE", "entity_role": "measure",
             "aggregations": {"default": "sum"}},
            {"name": "n", "sql_type": "INTEGER", "entity_role": "measure",
             "aggregations": {"default": "count"}},
        ]}
    if knowledge is not None:
        orders["knowledge"] = knowledge
    other = {"name": "items", "columns": [{"name": "item_id", "sql_type": "INTEGER"}],
             "knowledge": items or {}}
    return {"semantic_layer": {"name": "t", "warehouse": warehouse,
                               "tables": [orders, other], "metrics": metrics or []}}


def _metric(name="rev", measure="orders.amt", agg="sum", **extra) -> dict:
    return {"name": name, "type": "simple", "measure": measure, "agg": agg, **extra}


def _filter(doc: dict) -> str | None:
    return export_dbt(doc)[0]["metrics"][0].get("filter")


def _meta(doc: dict) -> dict:
    return export_dbt(doc)[0]["semantic_models"][0]["meta"]["semlayer"]


# ------------------------------------------------------------------ dbt meta --

def test_notes_and_filters_land_in_meta():
    rule = {**NOT_X, "scope": "measures", "reason": "cancelled"}
    mapped = {"expr": {"duckdb": "a", "snowflake": "b"}, "enforcement": "advisory"}
    meta = _meta(_doc({"usage_notes": ["closes on the 5th"], "required_filters": [rule, mapped]}))
    assert meta["usage_notes"] == ["closes on the 5th"]
    assert meta["required_filters"] == [rule, mapped]


def test_verified_queries_go_to_meta_and_are_reported():
    out, losses = export_dbt(_doc({"common_queries": [
        {"question": "q1", "sql": "select 1", "verified": True, "verified_by": "ana"},
        {"question": "q2", "sql": "select 2", "verified": False}]}))
    assert out["semantic_models"][0]["meta"]["semlayer"]["verified_queries"] == [
        {"question": "q1", "sql": "select 1", "verified_by": "ana"}]
    assert "saved_queries" not in out
    assert sum("queries on orders" in x for x in losses) == 2


# ----------------------------------------------------------- metric filters --

def test_required_filter_becomes_the_metric_filter():
    assert _filter(_doc({"required_filters": [NOT_X]}, [_metric()])) == "sts <> 'X'"


def test_existing_filter_is_kept_and_gains_the_conjunction():
    doc = _doc({"required_filters": [NOT_X]}, [_metric(filter="a = 1 OR b = 2")])
    assert _filter(doc) == "(a = 1 OR b = 2) AND (sts <> 'X')"


def test_rule_the_metric_already_states_is_not_repeated():
    doc = _doc({"required_filters": [NOT_X]}, [_metric(filter="sts <> 'X'")])
    assert _filter(doc) == "sts <> 'X'"


@pytest.mark.parametrize("metric", [
    _metric(agg="count"), _metric(agg="count_distinct"), _metric(agg="count_distinct_approx"),
    {"name": "n", "type": "simple", "measure": "orders.n"},   # agg from the column
])
def test_scope_measures_skips_counts(metric):
    assert _filter(_doc({"required_filters": [{**NOT_X, "scope": "measures"}]}, [metric])) is None
    assert _filter(_doc({"required_filters": [{**NOT_X, "scope": "all"}]}, [metric])) == NOT_X["expr"]


def test_scope_measures_applies_to_sums_and_ratios():
    ratio = {"name": "avg", "type": "ratio", "numerator": "orders.amt", "denominator": "orders.id"}
    for m in (_metric(), ratio):
        assert _filter(_doc({"required_filters": [{**NOT_X, "scope": "measures"}]}, [m]))


def test_map_expr_uses_the_warehouse_dialect():
    rule = {"expr": {"duckdb": "d", "snowflake": "s"}, "enforcement": "required"}
    doc = _doc({"required_filters": [rule]}, [_metric()], warehouse="snowflake:acct")
    assert _filter(doc) == "s"
    assert not any("no snowflake form" in x for x in export_dbt(doc)[1])


def test_map_expr_without_the_dialect_falls_back_and_says_so_once():
    rule = {"expr": {"bigquery": "b"}, "enforcement": "required"}
    doc = _doc({"required_filters": [rule]}, [_metric("a"), _metric("b")])
    out, losses = export_dbt(doc)
    assert [m["filter"] for m in out["metrics"]] == ["b", "b"]
    assert sum("no duckdb form" in x for x in losses) == 1


def test_other_tables_denominator_rule_is_a_loss():
    ratio = {"name": "per_item", "type": "ratio", "numerator": "orders.amt",
             "denominator": "items.item_id"}
    out, losses = export_dbt(_doc(None, [ratio], items={"required_filters": [NOT_X]}))
    assert "filter" not in out["metrics"][0]
    assert any("denominator table items" in x for x in losses)


def test_ratio_over_metric_names_leaves_the_rules_to_those_metrics():
    ratio = {"name": "avg", "type": "ratio", "numerator": "rev", "denominator": "n_orders"}
    doc = _doc({"required_filters": [NOT_X]},
               [_metric(), _metric("n_orders", "orders.id", "count"), ratio])
    rev, _, avg = export_dbt(doc)[0]["metrics"]
    assert rev["filter"] == NOT_X["expr"]
    assert avg["type_params"] == {"numerator": "rev", "denominator": "n_orders"}
    assert "filter" not in avg


# ------------------------------------------------------------------- losses --

def test_advisory_and_access_filters_are_one_loss_line_each():
    advisory = {"expr": "x", "enforcement": "advisory"}
    access = {"user_attribute": "region", "expr": "region = 'EU'"}
    out, losses = export_dbt(_doc({"required_filters": [advisory, advisory],
                                   "access_filters": [access, access]}, [_metric()]))
    assert "filter" not in out["metrics"][0]
    assert losses.count("advisory filter on orders has no dbt primitive; carried in meta only") == 1
    assert sum("access filters on orders" in x for x in losses) == 1


def test_export_without_knowledge_is_unchanged():
    out, losses = export_dbt(_doc(None, [_metric(filter="a = 1")]))
    assert out["semantic_models"][0]["meta"] == {
        "semlayer": {"table_type": "fact", "lifecycle": "inferred"}}
    assert out["metrics"] == [{"name": "rev", "type": "simple", "label": "rev",
                               "type_params": {"measure": "amt"}, "filter": "a = 1"}]
    assert losses == ["confidence/provenance: no dbt primitive — lifecycle carried in meta.semlayer"]


@pytest.mark.parametrize("path", GOLDS, ids=lambda p: p.stem)
def test_golds_gain_only_what_they_carry(path):
    doc = yaml.safe_load(path.read_text())
    sl = doc["semantic_layer"]
    out, _ = export_dbt(doc)
    source = {t["name"]: t.get("knowledge") or {} for t in sl["tables"]}
    for model in out["semantic_models"]:
        got = KNOWLEDGE_KEYS & set(model["meta"]["semlayer"])
        assert got == {k for k in ("usage_notes", "required_filters") if source[model["name"]].get(k)}
    # no gold has a `required` filter, so no gold metric's filter may move
    filters = {m["name"]: m.get("filter") for m in sl.get("metrics", [])}
    assert all(m.get("filter") == filters[m["name"]] for m in out["metrics"])


# ------------------------------------------------------------- table_detail --

def test_table_detail_returns_the_whole_block():
    k = {"required_filters": [NOT_X], "usage_notes": ["n"],
         "access_filters": [{"user_attribute": "region", "expr": "r"}],
         "common_queries": [{"question": "q", "sql": "s", "verified": False,
                             "verified_by": None, "source": "query_log"}]}
    got = get_table(_doc(k), "orders")
    assert {key: got[key] for key in k} == k
    assert got["common_queries_note"].startswith("verified: false entries are advisory")


def test_table_detail_note_only_when_something_is_unverified():
    q = {"question": "q", "sql": "s", "verified": True, "verified_by": "ana"}
    assert "common_queries_note" not in get_table(_doc({"common_queries": [q]}), "orders")
    assert not {"usage_notes", "required_filters", "access_filters", "common_queries",
                "common_queries_note"} & set(get_table(_doc({}), "orders"))


# --------------------------------------------------------- rendered context --

@pytest.mark.parametrize("path", GOLDS, ids=lambda p: p.stem)
def test_golds_render_as_they_did_before_the_bounds(path):
    """The rendered context keys recorded answers, so a fixture's must not move."""
    doc = yaml.safe_load(path.read_text())
    for t in doc["semantic_layer"]["tables"]:
        k = t.get("knowledge") or {}
        assert not k.get("access_filters")
        old = [f"  rule: {n[:220]}" for n in k.get("usage_notes", [])]
        if t.get("lifecycle") not in ("deprecated", "orphaned"):
            rendered = _compact_table(doc, t["name"]).splitlines()
            assert [ln for ln in rendered if ln.startswith("  rule: ")] == old


def test_usage_notes_are_bounded():
    lines = _table_header({"name": "t", "usage_notes": ["x" * 500] * 12}, "duckdb")
    rules = [ln.removeprefix("  rule: ") for ln in lines if ln.startswith("  rule: ")]
    assert [len(r) for r in rules] == [220] * 2 + [300] * 8


def test_access_filters_follow_required_filters():
    lines = _table_header({
        "name": "t", "grain": "g", "required_filters": [NOT_X],
        "access_filters": [{"user_attribute": "region", "expr": "r = 1"},
                           {"user_attribute": "team", "expr": {"snowflake": "s", "duckdb": "d"}}]},
                          "duckdb")
    assert "required_filter" in lines[1]
    assert lines[2:] == ["  access_filter: r = 1 (user_attribute: region)",
                         "  access_filter: d (user_attribute: team)", "  grain: g"]
