"""Handing a file of annotations to the person who owns the layer."""

import copy
import json

import pytest

from semlayer import knowledge as k
from semlayer import overlay
from semlayer.cli import main
from semlayer.errors import SpecError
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


def _alice(base):
    """Annotations with every kind of row, two proposals, and a table that has gone."""
    notes = overlay.new(base, "alice")
    notes["semantic_annotations"].update(
        tables=[{"ref": "orders", "ai_context": "Mine.", "synonyms": ["purchases"],
                 "usage_notes": ["Closes on the 5th.", "times are utc."],
                 "advisory_filters": [{"expr": "amt > 0", "reason": "mine"}],
                 "common_queries": [{"question": "q", "sql": "SELECT COUNT(*) FROM orders"}],
                 "columns": [{"ref": "amt", "description": "Gross."},
                             {"ref": "nope", "description": "x"}]},
                {"ref": "shops", "description": "Our shops.", "hidden": True},
                {"ref": "gone", "usage_notes": ["x"]}],
        metrics=[{"ref": "revenue", "synonyms": ["turnover"]}],
        routing=[{"intent": "refunds", "use": ["orders"]},
                 {"intent": "Daily sales", "use": ["orders", "shops"]}])
    tg = k.Target.overlay(notes, None, base)
    k.filter_rule(tg, "orders", "sts <> 'X'", "never", required=True, by="alice")
    k.deprecate(tg, "daily", "orders", "old", "alice")
    assert validate_annotations(notes, base).ok
    return notes


def test_rows_are_written_with_their_author_and_field():
    base = _shop()
    notes = _alice(base)
    held = copy.deepcopy(notes)
    r = overlay.promote(base, notes, "bob")
    _valid(base)
    assert notes == held                                # their copy is theirs
    t = _table(base)
    assert t["knowledge"]["usage_notes"] == ["Times are UTC.", "Closes on the 5th."]
    assert t["ai_context"] == "Loaded nightly.\nMine." and t["synonyms"] == ["sales", "purchases"]
    assert t["knowledge"]["required_filters"][0]["enforcement"] == "advisory"
    q = t["knowledge"]["common_queries"][0]
    assert q["verified"] is False and q["source"] == "human"
    assert t["lifecycle"] == "inferred"                 # nobody has reviewed anything
    assert {p["field"] for p in t["provenance"]} == {
        "usage_notes", "ai_context", "synonyms", "required_filters", "common_queries"}
    assert {(p["signal"], p["by"]) for p in t["provenance"]} == {("human", "alice")}
    assert _col(base, "amt")["description"] == "Gross."
    assert _table(base, "shops")["description"] == "Our shops."
    routing = base["semantic_layer"]["repo_knowledge"]["routing"]
    assert routing[0]["use"] == ["daily", "shops"]      # orders is on its avoid list
    assert routing[1]["intent"] == "refunds" and routing[1]["use"] == ["orders"]
    assert r.base_missing == ["orders.nope", "gone"]
    assert [s["where"] for s in r.skipped] == ["shops", "routing: Daily sales"]
    assert r.already == [{"where": "orders", "field": "usage_notes"}]


def test_proposals_arrive_pending_and_once():
    base = _shop()
    notes = _alice(base)
    r = overlay.promote(base, notes)
    held = base["semantic_layer"]["proposals"]
    assert [p["id"] for p in r.proposals_added] == [p["id"] for p in held]
    assert held == notes["semantic_annotations"]["proposals"]
    assert "required" not in {f["enforcement"] for f in
                              _table(base)["knowledge"]["required_filters"]}
    held[0]["status"] = "rejected"
    before = copy.deepcopy(base)
    again = overlay.promote(base, notes)
    assert base == before and not again.changed
    assert [p["status"] for p in again.proposals_known] == ["rejected", "pending"]


def test_a_proposal_that_no_longer_fits_is_left_behind():
    base = _shop()
    notes = overlay.new(base, "alice")
    tg = k.Target.overlay(notes, None, base)
    k.describe(tg, "orders.id", "The key.", "alice")
    k.metric(tg, "aov", {"type": "ratio", "numerator": "orders.amt",
                         "denominator": "orders.id"}, "alice")
    k.metric(base, "aov", {"type": "simple", "measure": "orders.amt", "agg": "avg"}, "bob")
    _table(base)["columns"] = [c for c in _table(base)["columns"] if c["name"] != "id"]
    r = overlay.promote(base, notes)
    assert r.base_missing == ["orders.id"] and "already exists" in r.skipped[0]["reason"]
    assert not r.changed


def test_a_second_description_becomes_a_question():
    base = _shop()
    notes = overlay.new(base, "alice")
    notes["semantic_annotations"]["tables"] = [{"ref": "orders", "description": "All orders."}]
    r = overlay.promote(base, notes)
    assert _table(base)["description"] == "One row per order."
    (p,) = base["semantic_layer"]["proposals"]
    assert (p["kind"], p["by"], r.written) == ("description", "alice", [])
    _valid(base)
    assert overlay.promote(base, notes).proposals_known[0]["id"] == p["id"]


def test_an_agents_annotations_stay_an_agents():
    base = _shop()
    notes = overlay.new(base, "claude/opus", "agent")
    notes["semantic_annotations"]["tables"] = [{"ref": "shops", "usage_notes": ["x"]}]
    overlay.promote(base, notes, "bob")
    (p,) = _table(base, "shops")["provenance"]
    assert (p["signal"], p["by"]) == ("agent", "claude/opus")


def test_annotations_for_another_layer_are_refused():
    other = _shop()
    other["semantic_layer"]["name"] = "other"
    with pytest.raises(SpecError, match="'other'"):
        overlay.promote(_shop(), overlay.new(other))


# ---------- the command ----------


@pytest.fixture
def files(tmp_path):
    layer, mine = tmp_path / "layer.yaml", tmp_path / "alice.yaml"
    save_document(layer, _shop())
    overlay.save(mine, _alice(_shop()))
    return layer, mine


def test_cli_dry_run_then_write(files, capsys):
    layer, mine = files
    before, theirs = layer.read_bytes(), mine.read_bytes()
    args = ["promote", str(layer), "--from", str(mine)]
    assert main([*args, "--dry-run"]) == 0
    dry = capsys.readouterr().out
    assert layer.read_bytes() == before and "not changed" in dry
    assert main(args) == 0
    out = capsys.readouterr().out
    for line in ("- orders: usage_notes", "required_filter on orders", "deprecation on daily",
                 "base_missing", "- gone", "hidden applies to its reader only", f"saved {layer}"):
        assert line in out, line
    assert out.split("saved")[0] == dry.split("dry run")[0]
    _valid(load_document(layer))
    assert mine.read_bytes() == theirs
    done = layer.read_bytes()
    assert main(args) == 0 and "nothing new" in capsys.readouterr().out
    assert layer.read_bytes() == done


def test_cli_json_and_the_default_file(files, capsys):
    layer, mine = files
    assert main(["promote", str(layer)]) == 2            # nothing of one's own yet
    capsys.readouterr()
    overlay.save(overlay.default_path("shop"), overlay.load(mine))
    assert main(["promote", str(layer), "--json", "--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["changed"] and out["dry_run"] and set(out) == {
        "changed", "dry_run", "written", "proposals_added", "proposals_known", "already",
        "base_missing", "skipped", "changes"}
