"""Two layers compared by object: what a reviewer has to see, in the order to see it."""

import copy
import json

import pytest
import yaml

from semlayer.cli import main
from semlayer.diff import Change, diff_layers, render


def _doc():
    return copy.deepcopy({"semantic_layer": {
        "spec_version": "0.7.0", "name": "shop",
        "tables": [
            {"name": "orders", "source": "main.orders", "description": "One row per order.",
             "lifecycle": "certified", "knowledge": {"usage_notes": ["Times are UTC."]},
             "columns": [{"name": "id", "sql_type": "INTEGER"},
                         {"name": "amt", "sql_type": "DECIMAL", "description": "Net."}]},
            {"name": "shops", "source": "main.shops",
             "columns": [{"name": "id", "sql_type": "INTEGER", "lifecycle": "reviewed"}]}],
        "relationships": [{"name": "o_s", "from": {"table": "orders", "columns": ["id"]},
                           "to": {"table": "shops", "columns": ["id"]},
                           "cardinality": "many_to_one"}],
        "metrics": [{"name": "revenue", "type": "simple", "measure": "orders.amt", "agg": "sum"}],
        "hierarchies": [{"name": "geo", "kind": "level", "levels": ["a", "b"]}],
        "aggregate_tables": [{"table": "daily", "aggregates": "orders",
                              "mapping_source": "heuristic"}],
        "repo_knowledge": {"routing": [{"intent": "sales", "use": ["orders"]}],
                           "domains": [{"name": "core", "tables": ["orders"]}]},
        "proposals": [{"id": "p-1", "kind": "description", "target": "orders",
                       "value": {"text": "x"}, "by": "ana", "signal": "human",
                       "date": "2026-12-24", "status": "pending"}],
        "review_notes": [{"date": "2026-12-24", "signal": "human", "question": "q-1",
                          "note": "ask finance"}]}})


def _table(doc, name="orders"):
    return next(t for t in doc["semantic_layer"]["tables"] if t["name"] == name)


def _short(changes):
    return [(c.where, c.field, c.kind) for c in changes]


def test_the_same_layer_in_another_order_has_no_differences():
    a, b = _doc(), _doc()
    b["semantic_layer"]["tables"].reverse()
    _table(b)["columns"].reverse()
    _table(b, "shops")["lifecycle"] = "inferred"            # what an absent one already means
    b["semantic_layer"]["proposals"][0]["decided_by"] = None
    assert diff_layers(a, b) == [] and render([]) == "no differences"


def test_a_lost_certification_comes_first_and_the_unreviewed_last():
    a, b = _doc(), _doc()
    _table(b)["columns"][1]["description"] = "Gross."                    # unreviewed
    _table(b)["knowledge"]["usage_notes"].append("Closes on the 5th.")   # certified table
    _table(b, "shops")["columns"][0]["lifecycle"] = "certified"
    _table(b)["lifecycle"] = "inferred"
    changes = diff_layers(a, b)
    assert _short(changes) == [("orders", "lifecycle", "lifecycle"),
                               ("shops.id", "lifecycle", "lifecycle"),
                               ("orders", "knowledge.usage_notes", "changed"),
                               ("orders.amt", "description", "changed")]
    assert changes[0] == Change("orders", "lifecycle", "certified", "inferred", "lifecycle", True)
    text = render(changes, "a.yaml", "b.yaml")
    assert text.startswith("# a.yaml -> b.yaml: 4 differences")
    assert "- orders: certified -> inferred" in text
    assert '  + "Closes on the 5th."' in text and "Times are UTC" not in text


@pytest.mark.parametrize("key,where,edit", [
    ("relationships", "relationships/o_s", {"cardinality": "one_to_one"}),
    ("metrics", "metrics/revenue", {"agg": "avg"}),
    ("hierarchies", "hierarchies/geo", {"levels": ["b"]}),
    ("aggregate_tables", "aggregate_tables/daily", {"aggregates": "shops"}),
    ("routing", "routing: sales", {"use": ["shops"]}),
    ("domains", "domains/core", {"tables": ["shops"]}),
    ("proposals", "proposals/p-1", {"status": "accepted"})])
def test_every_kind_of_object_is_named_added_removed_and_changed(key, where, edit):
    def holder(doc):
        sl = doc["semantic_layer"]
        return sl if key in sl else sl["repo_knowledge"]

    a, changed, gone = _doc(), _doc(), _doc()
    holder(changed)[key][0].update(edit)
    del holder(gone)[key]
    (field,) = edit
    assert _short(diff_layers(a, changed)) == [(where, field, "changed")]
    assert _short(diff_layers(a, gone)) == [(where, None, "removed")]
    assert _short(diff_layers(gone, a)) == [(where, None, "added")]


def test_removing_a_table_with_a_reviewed_column_is_not_among_the_rest():
    a, b = _doc(), _doc()
    b["semantic_layer"]["tables"].pop()
    b["semantic_layer"]["name"] = "store"
    b["semantic_layer"]["review_notes"][0]["note"] = "asked"
    changes = diff_layers(a, b)
    assert _short(changes) == [
        ("shops", None, "removed"), ("review_notes/q-1 2026-12-24", None, "removed"),
        ("review_notes/q-1 2026-12-24", None, "added"), ("semantic_layer", "name", "changed")]
    assert changes[0].protected


def test_values_that_python_calls_equal_are_still_told_apart():
    a, b = _doc(), _doc()
    _table(a)["columns"][1]["enum_values"] = [{"value": 1}]
    _table(b)["columns"][1]["enum_values"] = [{"value": True}]
    assert _short(diff_layers(a, b)) == [("orders.amt", "enum_values", "changed")]


def test_private_markers_are_not_part_of_a_layer():
    a, b = _doc(), _doc()
    b["semantic_layer"]["_private"] = {"dropped": []}
    _table(b).update(_private={"description": "x"}, _private_hidden=True)
    b["semantic_layer"]["repo_knowledge"]["routing"][0]["_private"] = True
    assert diff_layers(a, b) == []


def test_two_objects_with_one_name_do_not_hide_each_other():
    a, b = _doc(), _doc()
    b["semantic_layer"]["metrics"].append({**b["semantic_layer"]["metrics"][0], "agg": "avg"})
    assert _short(diff_layers(a, b)) == [("metrics/revenue#2", None, "added")]


def test_a_long_text_is_cut_where_it_changed():
    a, b = _doc(), _doc()
    _table(a)["description"], _table(b)["description"] = "x" * 400 + "OLD", "x" * 400 + "NEW"
    text = render(diff_layers(a, b))
    assert "OLD" in text and "NEW" in text and max(map(len, text.splitlines())) < 180


def test_a_second_signature_on_the_same_day_is_shown():
    entry = {"signal": "human", "by": "ana", "date": "2026-12-24", "field": "usage_notes",
             "detail": "added to usage_notes"}
    a, b = _doc(), _doc()
    _table(a)["provenance"], _table(b)["provenance"] = [entry], [entry, dict(entry)]
    assert render(diff_layers(a, b)).splitlines()[-1] == (
        "  + human ana 2026-12-24 (usage_notes): added to usage_notes")


def test_the_command_exits_as_git_diff_does(tmp_path, capsys):
    a, b = _doc(), _doc()
    _table(b)["lifecycle"] = "reviewed"
    paths = [tmp_path / "a.yaml", tmp_path / "b.yaml"]
    for path, doc in zip(paths, (a, b), strict=True):
        path.write_text(yaml.safe_dump(doc))
    one, two = map(str, paths)
    assert main(["diff", one, one]) == 0
    assert capsys.readouterr().out == "no differences\n"
    assert main(["diff", one, one, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["changes"] == []
    assert main(["diff", one, two, "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == {"a": one, "b": two, "differences": 1, "changes": [
        {"where": "orders", "field": "lifecycle", "old": "certified", "new": "reviewed",
         "kind": "lifecycle", "protected": True}]}
    assert main(["diff", one, str(tmp_path / "none.yaml")]) == 2
