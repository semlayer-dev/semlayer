"""The same statement from the layer's owner and from somebody who only reads it.

One table drives both: what the owner writes as `reviewed`, a reader proposes,
and what the owner writes as `applied`, a reader has to themselves.
"""

import copy
import json

import pytest

from semlayer import knowledge as k
from semlayer import overlay
from semlayer.cli import main
from semlayer.session import save_document
from semlayer.validate import load_document, validate_annotations, validate_document


def _shop():
    """A small layer: a described and an undescribed table, a metric, a route with an avoid."""
    return copy.deepcopy({"semantic_layer": {
        "spec_version": "0.7.0", "name": "shop", "warehouse": "duckdb:shop.duckdb",
        "tables": [
            {"name": "orders", "source": "main.orders", "description": "One row per order.",
             "ai_context": "Loaded nightly.", "synonyms": ["sales"], "lifecycle": "inferred",
             "knowledge": {"usage_notes": ["Times are UTC."]},
             "columns": [
                 {"name": "id", "sql_type": "INTEGER", "semantic_type": "identifier",
                  "entity_role": "primary_key", "description": "The order."},
                 {"name": "sts", "sql_type": "VARCHAR", "semantic_type": "status_code",
                  "entity_role": "dimension", "enum_values": [
                      {"value": "C", "meaning": "closed?", "decode_source": "llm_guess"}]},
                 {"name": "amt", "sql_type": "DECIMAL", "semantic_type": "monetary_value",
                  "entity_role": "measure", "aggregations": {"allowed": ["sum", "avg"],
                                                          "default": "sum"}},
                 {"name": "shop_id", "sql_type": "INTEGER", "semantic_type": "identifier",
                  "entity_role": "dimension"}]},
            {"name": "shops", "source": "main.shops", "columns": [
                {"name": "id", "sql_type": "INTEGER", "semantic_type": "identifier",
                 "entity_role": "primary_key"},
                {"name": "region", "sql_type": "VARCHAR"}]},
            {"name": "daily", "source": "main.daily", "columns": [
                {"name": "day", "sql_type": "DATE"}, {"name": "amt", "sql_type": "DECIMAL"}]}],
        "metrics": [{"name": "revenue", "type": "simple", "measure": "orders.amt", "agg": "sum"}],
        "repo_knowledge": {"routing": [
            {"intent": "daily sales", "use": ["daily"],
             "avoid": [{"table": "orders", "reason": "slow"}]}]}}})


def _table(doc, name="orders"):
    return next(t for t in doc["semantic_layer"]["tables"] if t["name"] == name)


def _col(doc, name, table="orders"):
    return next(c for c in _table(doc, table)["columns"] if c["name"] == name)


def _valid(doc):
    r = validate_document(doc)
    assert r.ok, r.errors

METRIC = {"type": "ratio", "numerator": "orders.amt", "denominator": "orders.id"}

# kind, target, value, the owner's cell, the reader's cell, the proposal's kind
CASES = [
    ("note", "orders", "Closes on the 5th.", "applied", "applied", None),
    ("describe", "shops", "Our shops.", "applied", "applied", None),
    ("describe", "shops.region", "Where.", "applied", "applied", None),
    ("describe", "orders", "Better.", "reviewed", "proposal", "description"),
    ("describe", "metrics/revenue", "Gross.", "applied", "proposal", "description"),
    ("synonym", "orders", ["purchases"], "applied", "applied", None),
    ("synonym", "orders.amt", "total,value", "applied", "applied", None),
    ("synonym", "metrics/revenue", "turnover", "applied", "applied", None),
    ("hide", "shops", None, "refused", "applied", None),
    ("filter", "orders", {"expr": "amt > 0"}, "applied", "applied", None),
    ("filter", "orders", {"expr": "sts <> 'X'", "enforcement": "required"}, "reviewed",
     "proposal", "required_filter"),
    ("deprecate", "daily", "orders", "reviewed", "proposal", "deprecation"),
    ("deprecate", "metrics/revenue", "orders.amt", "reviewed", "proposal", "deprecation"),
    ("route", "refunds", {"use": ["orders"]}, "reviewed", "applied", None),
    ("route", "refunds", {"avoid": [{"table": "daily", "reason": "net"}]}, "reviewed",
     "proposal", "routing_avoid"),
    ("fk", "orders.shop_id", "shops.id", "reviewed", "proposal", "foreign_key"),
    ("type", "orders.sts", "enum/dimension", "reviewed", "proposal", "column_type"),
    ("type", "orders", "fact", "reviewed", "proposal", "table_type"),
    ("query", "orders", {"question": "How many?", "sql": "SELECT COUNT(*) FROM orders"},
     "reviewed", "applied", None),
    ("metric", "aov", METRIC, "reviewed", "proposal", "metric"),
    ("decode", "orders.sts", {"value": "X", "meaning": "Cancelled"}, "reviewed", "proposal",
     "enum_decode"),
]
IDS = [f"{c[0]}-{i}" for i, c in enumerate(CASES)]


def _reader(base):
    notes = overlay.new(base, "alice")
    return k.Target.overlay(notes, "mine.yaml", base), notes


@pytest.mark.parametrize("kind,target,value,owner,_reader_cell,_proposal", CASES, ids=IDS)
def test_the_owner_writes_the_layer(kind, target, value, owner, _reader_cell, _proposal):
    doc = _shop()
    tg = k.Target.layer(doc, "layer.yaml")
    r = k.state(tg, kind, target, value, "why", "ana")
    assert r["cell"] == owner, r
    assert r["document"] == ("layer.yaml" if owner != "refused" else None)
    assert "proposals" not in doc["semantic_layer"]
    _valid(doc)
    if owner != "refused":
        assert not k.state(tg, kind, target, value, "why", "ana")["written"]


@pytest.mark.parametrize("kind,target,value,_owner,cell,proposal", CASES, ids=IDS)
def test_a_reader_writes_their_own_file(kind, target, value, _owner, cell, proposal):
    base = _shop()
    tg, notes = _reader(base)
    r = k.state(tg, kind, target, value, "why", "ana")
    assert r["cell"] == cell and r["written"] and r["document"] == "mine.yaml", r
    assert base == _shop()                              # only read
    check = validate_annotations(notes, base)
    assert check.ok and not check.warnings, (check.errors, check.warnings)
    held = notes["semantic_annotations"].get("proposals", [])
    assert [p["kind"] for p in held] == ([proposal] if proposal else [])
    for p in held:
        assert r["proposals"] == [p["id"]]
        assert (p["by"], p["signal"], p["status"]) == ("ana", "human", "pending")
        assert isinstance(p["date"], str) and p["checks"]
        assert all(c["result"] == "ok" for c in p["checks"])
    again = k.state(tg, kind, target, value, "another reason", "bo")
    assert not again["written"] and again["cell"] in (cell, "applied")
    assert notes["semantic_annotations"].get("proposals", []) == held


@pytest.mark.parametrize("kind,target,value", [
    ("note", "nope", "x"), ("note", "orders", " "), ("describe", "orders", ""),
    ("filter", "orders", {"expr": "nope = 1", "enforcement": "required"}),
    ("filter", "orders", {"expr": "id IN (SELECT id FROM shops)", "enforcement": "required"}),
    ("deprecate", "daily", "nope"), ("deprecate", "daily", "daily"),
    ("route", "i", {"use": ["nope"]}), ("fk", "orders.shop_id", "shops"),
    ("fk", "orders.shop_id", {"references": "shops.id", "relationship": "many_to_many"}),
    ("type", "orders.sts", "blob/dimension"), ("type", "orders", "cube"),
    ("query", "orders", {"question": "q", "sql": "DELETE FROM orders"}),
    ("metric", "revenue", METRIC), ("metric", "m", {"type": "ratio", "numerator": "orders.x"}),
    ("metric", "m", {"type": "simple", "measure": "orders.amt", "agg": "sum",
                     "filter": "nope = 1"}),
    ("decode", "orders.nope", {"value": "a", "meaning": "b"}),
    # what has no statement at all
    ("access_filter", "orders", "x"), ("lifecycle", "orders", "certified"), ("pii", "orders", "x"),
])
def test_both_are_refused_the_same_things(kind, target, value):
    doc = _shop()
    tg, notes = _reader(_shop())
    before = copy.deepcopy(notes)
    for where in (doc, tg):
        r = k.state(where, kind, target, value, "why", "ana")
        assert r["cell"] == "refused" and r["reason"] and not r["written"]
    assert doc == _shop() and notes == before


@pytest.mark.parametrize("value", [
    5, [1], {"a": 1}, {"aliases": 5}, {"expr": 5}, {"use": 5}, {"use": [5], "avoid": "x"},
    {"sql": 5, "question": 3}, {"value": {}, "meaning": []}, {"type": 5, "measure": 7},
    {"text": {}}, {"replacement": [1]}, {"semantic_type": []}])
def test_a_malformed_value_is_an_answer_not_a_crash(value):
    for kind in k.KINDS:
        for tg in (_shop(), _reader(_shop())[0]):
            assert k.state(tg, kind, "orders", value, "why", "ana")["cell"] in (
                "applied", "reviewed", "proposal", "refused")


def test_a_route_with_both_halves_is_split():
    base = _shop()
    tg, notes = _reader(base)
    r = k.route(tg, "refunds", ["orders"], [("daily", "net")], "alice")
    assert r["cell"] == "proposal" and "took effect for you" in r["reason"]
    sa = notes["semantic_annotations"]
    assert sa["routing"] == [{"intent": "refunds", "use": ["orders"]}]
    assert sa["proposals"][0]["value"] == {"intent": "refunds", "table": "daily", "reason": "net"}


def test_the_layers_own_notes_count_towards_the_limit():
    base = _shop()
    _table(base)["knowledge"]["usage_notes"] = [f"n{i}" for i in range(9)]
    tg, _ = _reader(base)
    assert k.note(tg, "orders", "x" * 300)["reason"] == "truncated to 220 characters"
    assert "limit" in k.note(tg, "orders", "eleven")["reason"]


def test_a_claim_already_ruled_on_is_recognised():
    base = _shop()
    tg, notes = _reader(base)
    k.describe(tg, "orders", "Better.", "alice")
    p = {**notes["semantic_annotations"]["proposals"].pop(), "status": "rejected",
         "decided_by": "bob", "decided": "2026-12-24", "note": "too vague"}
    base["semantic_layer"]["proposals"] = [p]
    r = k.describe(tg, "orders", "Better.", "carol")
    assert not r["written"] and r["proposals"] == [p["id"]]
    assert "rejected by bob on 2026-12-24: too vague" in r["reason"]


def test_provenance_names_the_field():
    doc = _shop()
    k.note(doc, "shops", "a", "ana")
    k.describe(doc, "shops", "b", "ana")
    k.synonym(doc, "shops", "c", "ana")
    k.filter_rule(doc, "shops", "id > 0", "d", by="ana")
    assert [p["field"] for p in _table(doc, "shops")["provenance"]] == [
        "usage_notes", "description", "synonyms", "required_filters"]


def test_writing_raises_the_version_that_has_these_fields():
    doc = _shop()
    doc["semantic_layer"]["spec_version"] = "0.6.0"
    k.note(doc, "nope", "x")
    assert doc["semantic_layer"]["spec_version"] == "0.6.0"
    k.note(doc, "orders", "x")
    assert doc["semantic_layer"]["spec_version"] == "0.7.0"


def test_a_filter_is_a_plain_string_unless_the_dialect_matters():
    doc = _shop()
    doc["semantic_layer"]["warehouse"] = "snowflake:DB"
    k.filter_rule(doc, "orders", "amt > 0", "a")
    k.filter_rule(doc, "orders", "sts ILIKE ANY ('a%', 'b%')", "b")
    exprs = [f["expr"] for f in _table(doc)["knowledge"]["required_filters"]]
    assert exprs[0] == "amt > 0" and set(exprs[1]) == {"snowflake"}
    from semlayer.cq.answer import _compact_table
    text = _compact_table(doc, "orders")
    assert "sts ILIKE ANY" in text and "{" not in text


# ---------- who owns the file ----------


@pytest.fixture
def layer(tmp_path):
    p = tmp_path / "layer.yaml"
    save_document(p, _shop())
    return p


def _say(layer, *args):
    return main(["annotate", str(layer), *args, "--by", "alice"])


def test_cli_a_writable_layer_is_the_owners(layer, capsys):
    assert _say(layer, "note", "orders", "x") == 0
    assert capsys.readouterr().out == f"applied: note on orders -> {layer}\n"
    assert not overlay.default_path("shop").exists()


def test_cli_an_unwritable_layer_goes_to_the_private_file(layer, capsys, monkeypatch):
    monkeypatch.setattr("os.access", lambda path, mode: False)
    before = layer.read_bytes()
    assert _say(layer, "filter", "orders", "--expr", "sts <> 'X'", "--required",
                "--reason", "never") == 0
    out = capsys.readouterr().out.splitlines()
    mine = overlay.default_path("shop")
    assert "not writable by you" in out[0]
    assert out[1] == f"proposal: filter on orders -> {mine}"
    assert layer.read_bytes() == before
    assert main(["validate", str(mine), "--base", str(layer)]) == 0


def test_cli_private_takes_a_path_and_json(layer, tmp_path, capsys):
    mine = tmp_path / "mine.yaml"
    assert _say(layer, "note", "orders", "x", "--json", "--private", str(mine)) == 0
    assert json.loads(capsys.readouterr().out)["document"] == str(mine)
    # a layer is not a place for annotations, and is not overwritten by them
    before = layer.read_bytes()
    assert _say(layer, "note", "orders", "x", "--private", str(layer)) == 2
    assert layer.read_bytes() == before


def test_cli_hide_is_always_private(layer, capsys):
    before = layer.read_bytes()
    assert _say(layer, "hide", "shops") == 0
    assert str(overlay.default_path("shop")) in capsys.readouterr().out
    assert layer.read_bytes() == before


def test_cli_documents_without_a_key_never_build_a_client(layer, tmp_path, capsys, monkeypatch):
    def built(**kw):
        raise AssertionError("a model client was constructed")

    monkeypatch.setattr("semlayer.llm.provider.AnthropicProvider", built)
    (tmp_path / "dd.csv").write_text("table,column,description\nshops,region,Sales region\n")
    before = layer.read_bytes()
    assert main(["annotate", str(layer), "--context", str(tmp_path / "dd.csv"), "--no-llm",
                 "--private", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["descriptions"] == ["shops.region"] and layer.read_bytes() == before
    assert load_document(out["document"])["semantic_annotations"]["tables"][0]["ref"] == "shops"


def test_cli_validate_base_reports_a_mismatch(layer, tmp_path, capsys):
    other = _shop()
    other["semantic_layer"]["name"] = "other"
    mine = tmp_path / "mine.yaml"
    overlay.save(mine, overlay.new(other))
    assert main(["validate", str(mine)]) == 0
    assert main(["validate", str(mine), "--base", str(layer)]) == 1
    assert "'other'" in capsys.readouterr().out
