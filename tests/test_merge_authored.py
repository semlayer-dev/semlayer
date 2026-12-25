"""What somebody wrote, across a re-inference that never heard of it."""

import copy

import pytest

from semlayer import knowledge as k
from semlayer import review
from semlayer.context import DictEntry, apply_dictionary
from semlayer.merge import merge_layer, render_report
from semlayer.validate import validate_document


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


def _reinferred():
    """The same warehouse seen again, by a model with new words for everything."""
    doc = _shop()
    t = _table(doc)
    t.update(description="Order table.", ai_context="Fresh.", synonyms=["order"],
             knowledge={"usage_notes": ["Fresh note."],
                        "required_filters": [{"expr": "amt > 1", "enforcement": "advisory"}]},
             provenance=[{"signal": "llm", "detail": "described"}])
    _col(doc, "amt").update(description="Fresh amount.", cardinality={"distinct": 3, "method": "exact",
                                            "lower_bound": 3, "upper_bound": 3},
                            provenance=[{"signal": "llm", "detail": "typed"}])
    return doc


def _entry(signal, field, by="x"):
    return {"signal": signal, "field": field, "by": by, "detail": "d"}


def test_documents_own_lists_travel_with_the_base():
    base = _shop()
    k.describe(k.Target.layer(base, suggest=True), "orders", "Better.", "alice")
    base["semantic_layer"]["review_notes"] = [
        {"date": "2026-12-24", "signal": "human", "question": "q-1", "note": "n"}]
    before = copy.deepcopy({key: base["semantic_layer"][key]
                            for key in ("proposals", "review_notes")})
    merge_layer(base, _reinferred())
    assert {key: base["semantic_layer"][key] for key in before} == before
    _valid(base)


@pytest.mark.parametrize("signal", ["human", "agent", "docs"])
def test_each_authored_field_outlives_a_fresh_guess(signal):
    base = _shop()
    who = k.Signer("ana", signal)
    k.note(base, "orders", "Closes on the 5th.", who)
    k.synonym(base, "orders", "purchases", who)
    k.filter_rule(base, "orders", "amt > 0", "mine", by=who)
    k.describe(base, "orders.amt", "Gross.", who)
    held = copy.deepcopy(_table(base))
    report = merge_layer(base, _reinferred())
    t = _table(base)
    assert t["knowledge"] == held["knowledge"] and t["synonyms"] == held["synonyms"]
    assert _col(base, "amt")["description"] == "Gross."
    assert t["lifecycle"] == "inferred"
    assert report.authored == ["orders (required_filters)", "orders (synonyms)",
                               "orders (usage_notes)", "orders.amt (description)"]
    text = render_report(report)
    assert "## Preserved (authored)" in text and "- orders (usage_notes)" in text
    _valid(base)
    # the author is still named, so the next re-inference is held off too
    assert {p["field"] for p in t["provenance"] if p["signal"] == signal} == {
        "usage_notes", "synonyms", "required_filters"}
    after = copy.deepcopy(base)
    merge_layer(base, _reinferred())
    assert base == after


def test_only_the_authored_field_is_held():
    base = _shop()
    k.note(base, "orders", "Closes on the 5th.", "ana")
    base["semantic_layer"]["tables"][0]["columns"].pop()      # a new shape earns new prose
    merge_layer(base, _reinferred())
    t = _table(base)
    assert t["description"] == "Order table." and t["synonyms"] == ["order"]
    assert t["knowledge"]["required_filters"] == [{"expr": "amt > 1", "enforcement": "advisory"}]
    assert "Closes on the 5th." in t["knowledge"]["usage_notes"]


def test_an_entry_without_a_field_protects_nothing():
    base = _shop()
    _col(base, "amt").update(description="Old.", provenance=[{"signal": "human", "detail": "d"}])
    report = merge_layer(base, _reinferred())
    assert _col(base, "amt")["description"] == "Fresh amount." and not report.authored


@pytest.mark.parametrize("old,new,wins", [
    ("docs", "docs", "new"), ("docs", "agent", "new"), ("docs", "human", "new"),
    ("agent", "docs", "old"), ("human", "agent", "old"), ("human", "human", "new"),
    ("human", "docs", "old"), ("docs", "llm", "old"), ("docs", None, "old")])
def test_an_equal_or_stronger_author_replaces(old, new, wins):
    base, incoming = _shop(), _reinferred()
    # same type and statistics: the case where fresh prose is normally discarded
    _col(base, "amt").update(description="old", cardinality={"distinct": 3, "method": "exact",
                                            "lower_bound": 3, "upper_bound": 3},
                             provenance=[_entry(old, "description")])
    _col(incoming, "amt").update(description="new", provenance=(
        [_entry(new, "description")] if new else []))
    merge_layer(base, incoming)
    c = _col(base, "amt")
    assert c["description"] == wins
    authors = [p["signal"] for p in c["provenance"] if p.get("field") == "description"]
    assert authors == [new if wins == "new" else old]


def test_a_corrected_dictionary_replaces_the_old_one():
    base, incoming = _shop(), _shop()
    for doc, text in ((base, "Net."), (incoming, "Gross.")):
        apply_dictionary(doc, [DictEntry(table="orders", column="amt", description=text,
                                         source="dd.csv")])
    merge_layer(base, incoming)
    assert _col(base, "amt")["description"] == "Gross."


def test_a_key_outside_the_scope_keeps_its_column_and_its_words():
    base = _shop()
    k.describe(base, "orders.shop_id", "Which shop.", "ana")
    c = _col(base, "shop_id")
    c.update(entity_role="foreign_key", foreign_key={"references": "shops.id"})
    incoming = _reinferred()
    incoming["semantic_layer"]["tables"] = incoming["semantic_layer"]["tables"][:1]
    _col(incoming, "shop_id").update(description="Fresh.", provenance=[{"signal": "llm"}])
    merge_layer(base, incoming, scope={"orders"})
    c = _col(base, "shop_id")
    assert c["description"] == "Which shop." and c["foreign_key"]["references"] == "shops.id"


def test_an_accepted_proposal_is_protected_like_any_verdict():
    base = _shop()
    k.filter_rule(k.Target.layer(base, suggest=True), "orders", "sts <> 'X'", "never",
                  required=True, by="alice")
    (q,) = [q for q in review.group(review.collect(base), base)[0] if q.kind == "proposal"]
    review.set_author("bob")
    try:
        review.answer(base, q, "accept")
    finally:
        review.set_author(None)
    assert _table(base)["lifecycle"] == "reviewed"
    knowledge = copy.deepcopy(_table(base)["knowledge"])
    report = merge_layer(base, _reinferred())
    assert "orders" in report.protected and _table(base)["knowledge"] == knowledge
    assert base["semantic_layer"]["proposals"][0]["status"] == "accepted"
    _valid(base)
