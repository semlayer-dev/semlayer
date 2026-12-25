"""Annotations laid over a layer their author does not own.

What matters: the layer in hand is never changed, nothing private goes
unmarked, and a row whose object has gone is reported rather than lost.
"""

import copy
import json

import pytest

from semlayer import knowledge as k
from semlayer import overlay
from semlayer.cli import main
from semlayer.errors import SpecError
from semlayer.session import Session, save_document
from semlayer.setdoc import load_set
from semlayer.validate import validate_annotations, validate_document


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


def _notes(base, **sections):
    doc = overlay.new(base, "alice")
    doc["semantic_annotations"].update(sections)
    r = validate_annotations(doc, base)
    assert r.ok, r.errors
    return doc


def _compose(base, **sections):
    before = copy.deepcopy(base)
    view, missing = overlay.compose(base, _notes(base, **sections))
    assert base == before
    return view, missing


# ---------- the file ----------


def test_new_names_its_base_exactly():
    sa = overlay.new(_shop(), "alice", "agent")["semantic_annotations"]
    assert sa == {"spec_version": "0.7.0", "author": {"by": "alice", "signal": "agent"},
                  "base": {"name": "shop", "warehouse": "duckdb:shop.duckdb"}}


def test_default_path_stays_in_its_directory(tmp_path):
    root = tmp_path / "semlayer-home" / "annotations"
    assert overlay.default_path("shop") == root / "shop.yaml"
    odd = [overlay.default_path(n) for n in ("../../etc/x", "a/b", "a_b", "a b", "..", "")]
    assert all(p.parent == root and p.name.endswith(".yaml") for p in odd)
    assert len(set(odd)) == len(odd)


@pytest.mark.parametrize("text,says", [
    ("semantic_layer: {name: x}", "not an annotations document"), ("a: [", "yaml"),
    ("semantic_annotations: {spec_version: 0.7.0, base: {name: other}}", "'other'"),
    ("semantic_annotations: {spec_version: 0.7.0, base: {name: shop, warehouse: pg}}", "'pg'"),
    ("semantic_annotations: {spec_version: 0.7.0, base: {name: shop}, tables: "
     "[{ref: orders, lifecycle: certified}]}", "lifecycle")])
def test_an_unusable_file_is_refused(tmp_path, text, says):
    p = tmp_path / "a.yaml"
    p.write_text(text)
    with pytest.raises(SpecError, match=says):
        overlay.load_for(_shop(), p)


# ---------- composing ----------


def test_every_kind_of_row_is_added_and_marked():
    view, missing = _compose(
        _shop(),
        tables=[{"ref": "orders", "ai_context": "Mine.", "synonyms": ["purchases", "Sales"],
                 "usage_notes": ["Closes on the 5th."],
                 "advisory_filters": [{"expr": "amt > 0", "reason": "my view"}],
                 "common_queries": [{"question": "q", "sql": "SELECT 1"}],
                 "columns": [{"ref": "amt", "description": "Gross.", "synonyms": ["total"]}]},
                {"ref": "shops", "description": "Our shops.", "hidden": True}],
        metrics=[{"ref": "revenue", "synonyms": ["turnover"]}],
        routing=[{"intent": "daily sales", "use": ["orders"]}])
    assert missing == []
    t = _table(view)
    assert t["ai_context"] == "Loaded nightly.\nMine."
    assert t["synonyms"] == ["sales", "purchases"]
    assert t["knowledge"]["usage_notes"] == ["Times are UTC.", "Closes on the 5th."]
    mine = {"expr": "amt > 0", "enforcement": "advisory", "scope": "all", "reason": "my view"}
    query = {"question": "q", "sql": "SELECT 1", "verified": False, "source": "human"}
    assert t["knowledge"]["required_filters"] == [mine]
    assert t["_private"] == {"ai_context": "Mine.", "synonyms": ["purchases"],
                             "usage_notes": ["Closes on the 5th."], "required_filters": [mine],
                             "common_queries": [query]}
    assert _col(view, "amt")["_private"] == {"description": "Gross.", "synonyms": ["total"]}
    assert "_private" not in _col(view, "id")
    shops = _table(view, "shops")
    assert shops["_private_hidden"] and shops["_private"] == {"description": "Our shops."}
    assert view["semantic_layer"]["metrics"][0]["_private"] == {"synonyms": ["turnover"]}
    routing = view["semantic_layer"]["repo_knowledge"]["routing"]
    assert routing[0] == {"intent": "daily sales", "use": ["orders"], "_private": True}
    assert routing[1]["avoid"] == [{"table": "orders", "reason": "slow"}]
    assert "_private" not in _table(view, "daily")


def test_a_description_is_demoted_once_the_layer_has_its_own():
    view, _ = _compose(_shop(), tables=[{"ref": "orders", "description": "All orders."}])
    t = _table(view)
    assert t["description"] == "One row per order."
    assert t["ai_context"].endswith("\nAll orders.")
    assert t["_private"] == {"ai_context": "All orders."}
    assert view["semantic_layer"]["_private"]["demoted"] == ["orders"]


def test_missing_objects_are_reported_and_the_rest_applies():
    view, missing = _compose(
        _shop(),
        tables=[{"ref": "gone", "usage_notes": ["x"]},
                {"ref": "orders", "columns": [{"ref": "nope", "description": "x"},
                                              {"ref": "amt", "description": "Gross."}]}],
        metrics=[{"ref": "margin", "synonyms": ["m"]}],
        routing=[{"intent": "i", "use": ["gone", "shops"]}, {"intent": "j", "use": ["gone"]}])
    assert missing == ["gone", "orders.nope", "metrics/margin"]
    assert _col(view, "amt")["description"] == "Gross."
    routing = view["semantic_layer"]["repo_knowledge"]["routing"]
    assert [r["use"] for r in routing] == [["shops"], ["daily"]]


def test_notes_stay_within_the_limit_of_both_files_together():
    base = _shop()
    _table(base)["knowledge"]["usage_notes"] = [f"n{i}" for i in range(9)]
    view, _ = _compose(base, tables=[{"ref": "orders", "usage_notes": ["N1", "a", "b"]}])
    assert _table(view)["knowledge"]["usage_notes"][8:] == ["n8", "a"]
    assert view["semantic_layer"]["_private"]["dropped"] == ["orders: b"]


def test_proposals_are_never_applied():
    base = _shop()
    notes = overlay.new(base, "alice")
    tg = k.Target.overlay(notes, None, base)
    k.filter_rule(tg, "orders", "sts <> 'X'", "never", required=True, by="alice")
    k.deprecate(tg, "daily", "orders", "old", "alice")
    view, _ = overlay.compose(base, notes)
    body = {key: v for key, v in view["semantic_layer"].items() if key != "_private"}
    assert body == base["semantic_layer"]
    assert [p["target"] for p in overlay.pending(notes, base)] == ["orders", "daily"]
    assert [p["held_in"] for p in overlay.pending(notes, base, "ORDERS")] == ["annotations"]
    assert overlay.pending(notes, base, "shops") == []


def test_a_ruling_in_the_layer_settles_the_authors_copy():
    base, notes = _shop(), None
    notes = overlay.new(base, "alice")
    k.describe(k.Target.overlay(notes, None, base), "orders", "Mine.", "alice")
    ruled = {**notes["semantic_annotations"]["proposals"][0], "status": "rejected"}
    base["semantic_layer"]["proposals"] = [ruled]
    assert overlay.pending(notes, base) == []
    assert overlay.decided(notes, base) == [ruled]


# ---------- a hub ----------


@pytest.fixture
def hub(tmp_path):
    save_document(tmp_path / "shop.yaml", _shop())
    p = tmp_path / "acme.yaml"
    p.write_text("semantic_layer:\n  spec_version: 0.7.0\n  name: acme\n  members:\n"
                 "  - {name: shop, path: shop.yaml}\n")
    return p


def test_a_hub_is_annotated_by_qualified_name(hub):
    base = load_set(hub).doc
    notes = overlay.new(base, "alice")
    tg = k.Target.overlay(notes, None, base)
    assert k.note(tg, "shop/orders", "Mine.")["cell"] == "applied"
    assert k.fk(tg, "shop/orders.shop_id", "shop/shops.id", "alice")["cell"] == "proposal"
    bare = k.note(tg, "orders", "x")
    assert bare["cell"] == "refused" and "member/table" in bare["reason"]
    member = k.note(k.Target.overlay(notes, None, _shop()), "shop/orders", "x")
    assert "not a hub" in member["reason"] and "not both" in member["reason"]
    assert validate_annotations(notes, base).ok
    view, missing = overlay.compose(base, notes)
    assert not missing and _table(view, "shop/orders")["_private"] == {"usage_notes": ["Mine."]}
    with pytest.raises(SpecError, match="hub"):
        overlay.promote(base, notes)


def test_cli_a_hub_takes_private_annotations_only(hub, capsys):
    before = hub.read_bytes()
    assert main(["annotate", str(hub), "note", "shop/orders", "x"]) == 2
    assert main(["annotate", str(hub), "note", "shop/orders", "x", "--private"]) == 0
    assert overlay.default_path("acme").is_file() and hub.read_bytes() == before


# ---------- the session ----------


@pytest.fixture
def session(tmp_path):
    save_document(tmp_path / "layer.yaml", _shop())
    s = Session()
    s.load(tmp_path / "layer.yaml")
    return s


def test_session_writes_through_and_never_to_the_layer(session):
    before = session.layer_path.read_bytes()
    assert session.doc is session.base_doc and session.status()["overlay"] is None
    r = session.propose("note", "orders", {"text": "Closes on the 5th."}, by="alice")
    path = overlay.default_path("shop")
    assert (r["cell"], r["document"]) == ("applied", str(path))
    assert _table(session.doc)["_private"] == {"usage_notes": ["Closes on the 5th."]}
    r = session.propose("filter", "orders", {"expr": "sts <> 'X'", "enforcement": "required"},
                        "never", ["handbook"], by="claude/opus", signal="agent")
    assert r["cell"] == "proposal"
    assert session.person == "alice"                    # an agent's name is not the person's
    (p,) = session.pending_proposals("orders")
    assert (p["id"], p["by"], p["signal"], p["evidence"]) == (
        r["proposals"][0], "claude/opus", "agent", ["handbook"])
    st = session.status()["overlay"]
    assert (st["rows"], st["pending_proposals"], st["author"]["by"]) == (1, 1, "alice")
    assert session.layer_path.read_bytes() == before
    assert validate_annotations(overlay.load(path), session.base_doc).ok

    again = Session()
    again.load(session.layer_path)
    assert again.doc == session.doc


def test_session_refusals_write_nothing(session):
    for args in [("filter", "orders", {"expr": "nope = 1"}), ("note", "nope", "x"),
                 ("dance", "orders", "x"), ("filter", "orders", {"x": 1}),
                 ("route", "i", {"avoid": ["orders"]}), ("type", "orders.amt", "blob/measure"),
                 ("filter", "orders", {"expr": "amt > 0", "enforcement": "maybe"})]:
        r = session.propose(*args, by="alice")
        assert r["cell"] == "refused" and r["reason"] and r["document"] is None, args
    assert not overlay.default_path("shop").exists()


def test_session_saves_and_exports_the_shared_layer_only(session, tmp_path):
    session.propose("note", "orders", "SECRETNOTE", by="alice")
    session.save_layer(str(tmp_path / "copy.yaml"))
    session.export_layer("dbt", str(tmp_path / "dbt.yaml"))
    key = next(q.key for q in _questions(session.base_doc))
    r = session.review_answer(key, "accept", "person", by="bob")
    assert r["recorded"]
    for name in ("copy.yaml", "dbt.yaml"):
        text = (tmp_path / name).read_text()
        assert "SECRETNOTE" not in text and "_private" not in text
    assert "_private" in _table(session.doc)            # and still in view


def _questions(doc):
    from semlayer.review import collect, group
    return group(collect(doc), doc)[0]


def test_session_serves_the_layer_when_the_annotations_are_broken(session):
    path = overlay.default_path("shop")
    path.parent.mkdir(parents=True)
    path.write_text("semantic_annotations: {spec_version: 0.7.0, base: {name: other}}")
    session.load(session.layer_path)
    assert session.doc is session.base_doc
    assert "'other'" in session.status()["overlay"]["error"]
    r = session.propose("note", "orders", "x", by="alice")
    assert r["cell"] == "refused" and "name: other" in path.read_text()


def test_session_sees_what_a_terminal_wrote(session):
    session.propose("note", "orders", "one", by="alice")
    assert main(["annotate", str(session.layer_path), "note", "orders", "two", "--private"]) == 0
    session.propose("note", "orders", "three", by="alice")
    assert _table(session.doc)["_private"]["usage_notes"] == ["one", "two", "three"]


def test_session_status_names_rows_whose_object_is_gone(session):
    session.propose("note", "shops", "x", by="alice")
    base = session.base_doc
    base["semantic_layer"]["tables"] = [t for t in base["semantic_layer"]["tables"]
                                        if t["name"] != "shops"]
    session.doc = base
    assert session.overlay_status()["base_missing"] == ["shops"]
    assert "shops" in overlay.default_path("shop").read_text()


def test_session_without_a_layer():
    s = Session()
    assert s.propose("note", "orders", "x")["state"] == "no_layer"
    assert s.pending_proposals() == [] and s.overlay_status()["exists"] is False


# ---------- documents ----------


class Stub:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def complete(self, system, user, max_tokens=1500):
        self.calls.append(json.loads(user))
        return json.dumps(self.reply)


REPLY = {"description": "Ignored: it has one.", "usage_notes": ["Closes on the 5th."],
         "statements": [
             {"kind": "filter", "text": "Never count cancelled orders.", "expr": "sts <> 'X'"},
             {"kind": "filter", "text": "Skip tests.", "expr": "is_test = false"},
             {"kind": "deprecation", "text": "Use daily.", "replacement": "daily"},
             {"kind": "routing", "text": "Not for forecasts.", "intent": "forecast",
              "avoid": "orders"},
             {"kind": "routing", "text": "Use orders for refunds.", "intent": "refunds"}]}


def _handbook(tmp_path):
    (tmp_path / "handbook.md").write_text(
        "# orders\n`sts`: C = Completed\n\naov = orders.amt / orders.id\n")
    (tmp_path / "dd.csv").write_text(
        "table,column,type,description\nshops,region,geo_region,Sales region\n"
        "orders,amt,quantity,Units\n")
    return [str(tmp_path / "handbook.md"), str(tmp_path / "dd.csv")]


def test_documents_without_a_model(session, tmp_path):
    r = session.annotate_docs(_handbook(tmp_path), no_llm=True, by="alice")
    assert r["used_llm"] is False and r["document"] == str(overlay.default_path("shop"))
    assert sorted(r["descriptions"]) == ["orders.amt", "shops.region"]
    # a decode, a metric and two types change what a query returns
    assert sorted((p["kind"], p["target"]) for p in r["proposals"]) == [
        ("decode", "orders.sts"), ("metric", "metrics/aov"),
        ("type", "orders.amt"), ("type", "shops.region")]
    assert r["cells"]["proposal"] == 4 and r["decodes_confirmed"] == []
    assert _col(session.doc, "amt")["semantic_type"] == "monetary_value"
    assert all("handbook.md" in p["evidence"][0] or "dd.csv" in p["evidence"][0]
               for p in session.pending_proposals())
    assert validate_annotations(overlay.load(r["document"]), session.base_doc).ok
    again = session.annotate_docs(_handbook(tmp_path), no_llm=True, by="alice")
    assert not again["written"] and len(again["proposals_known"]) == 4


def test_documents_with_a_model_propose_what_passes_the_checks(session, tmp_path):
    stub = Stub(REPLY)
    r = session.annotate_docs(_handbook(tmp_path)[:1], llm=stub, by="alice")
    assert r["used_llm"] and [c["table"] for c in stub.calls] == ["orders"]
    assert stub.calls[0]["sql_dialect"] == "duckdb" and "sts" in stub.calls[0]["all_columns"]
    kinds = {p["kind"]: p for p in session.pending_proposals("orders")}
    assert set(kinds) == {"required_filter", "deprecation", "routing_avoid", "enum_decode",
                          "metric"}
    p = kinds["required_filter"]
    assert p["value"]["expr"] == "sts <> 'X'" and p["reason"] == "Never count cancelled orders."
    assert p["evidence"] == ["handbook.md (read by a model)"]
    assert [(u["text"], "is_test" in u["reason"]) for u in r["unplaced"]] == [
        ("Skip tests.", True), ("Use orders for refunds.", False)]
    assert _table(session.doc)["_private"] == {"usage_notes": ["Closes on the 5th."]}
    assert _table(session.doc)["description"] == "One row per order."


def test_documents_that_cannot_be_read(session):
    assert "error" in session.annotate_docs(["/no/such/file.md"], no_llm=True)
