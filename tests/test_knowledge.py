"""Statements the owner writes straight into a layer.

Each kind is accepted once and refused at least once, and every document a
statement leaves behind still validates.
"""

import json
import shutil
from pathlib import Path

import pytest

from semlayer import knowledge as k
from semlayer import review
from semlayer.cli import main
from semlayer.compile import _join_paths
from semlayer.validate import load_document, validate_document

GOLD = Path(__file__).resolve().parent.parent / "fixtures" / "golds" / "messy_mart.yaml"


@pytest.fixture
def doc():
    d = load_document(GOLD)
    yield d
    r = validate_document(d)
    assert r.ok, r.errors


def _table(doc, name):
    return k.find_table(doc, name)


def _col(doc, ref):
    return k.find_column(doc, ref)[1]


def _last(obj):
    return obj["provenance"][-1]


def _refused(r):
    assert r["cell"] == "refused" and r["written"] is False and r["reason"]
    return r["reason"]


# ---------- prose ----------


def test_note(doc):
    r = k.note(doc, "ord_hdr", "  Books close\n on the 5th. ", "ana")
    assert r == {"written": True, "kind": "note", "cell": "applied", "where": "ord_hdr",
                 "reason": None, "document": None}
    t = _table(doc, "ord_hdr")
    assert t["knowledge"]["usage_notes"][-1] == "Books close on the 5th."
    assert "lifecycle" not in t
    assert _last(t)["signal"] == "human" and _last(t)["by"] == "ana" and _last(t)["date"]
    assert "usage_notes" in _last(t)["detail"]
    again = k.note(doc, "ord_hdr", "books close on the 5th.")
    assert not again["written"] and again["cell"] == "applied"


def test_note_caps_and_refusals(doc):
    r = k.note(doc, "dept_dim", "x" * 221)
    assert r["written"] and "220" in r["reason"]
    assert len(_table(doc, "dept_dim")["knowledge"]["usage_notes"][0]) == 220
    for i in range(9):
        assert k.note(doc, "dept_dim", f"n{i}")["written"]
    assert "limit" in _refused(k.note(doc, "dept_dim", "eleven"))
    assert "empty" in _refused(k.note(doc, "ord_hdr", "  "))
    assert "ord_hdr" in _refused(k.note(doc, "ord_hrd", "x"))     # names the near miss


def test_describe(doc):
    assert k.describe(doc, "ord_hdr", "Orders.")["cell"] == "applied"
    assert "lifecycle" not in _table(doc, "ord_hdr")
    old = _col(doc, "ord_hdr.cust_id")["description"]
    assert k.describe(doc, "ord_hdr.cust_id", "The buyer.", "ana")["cell"] == "reviewed"
    c = _col(doc, "ord_hdr.cust_id")
    assert c["description"] == "The buyer." and c["lifecycle"] == "reviewed"
    assert old in _last(c)["detail"]
    _refused(k.describe(doc, "ord_hdr.nope", "x"))
    _refused(k.describe(doc, "ord_hdr", " "))


def test_synonym(doc):
    assert k.synonym(doc, "ord_hdr", "orders, Orders,ORD_HDR,sales")["cell"] == "applied"
    assert _table(doc, "ord_hdr")["synonyms"] == ["orders", "sales"]
    assert k.synonym(doc, "metrics/order_count", "orders placed")["where"] == "metrics/order_count"
    assert k.synonym(doc, "ord_hdr.sts_cd", "status")["written"]
    assert not k.synonym(doc, "ord_hdr.sts_cd", "Status")["written"]
    _refused(k.synonym(doc, "metrics/nope", "x"))
    _refused(k.synonym(doc, "ord_hdr", " , "))


# ---------- filter ----------


def test_filter_advisory_then_required(doc):
    assert k.filter_rule(doc, "ord_hdr", "sts_cd != 'X'", "cancelled")["cell"] == "applied"
    t = _table(doc, "ord_hdr")
    assert t["knowledge"]["required_filters"] == [
        {"expr": "sts_cd <> 'X'", "enforcement": "advisory", "reason": "cancelled", "scope": "all"}]
    assert "lifecycle" not in t
    r = k.filter_rule(doc, "ord_hdr", "ord_hdr.sts_cd <> 'X' -- note", "never", required=True)
    assert r["cell"] == "reviewed" and r["written"]
    assert [f["enforcement"] for f in t["knowledge"]["required_filters"]] == ["required"]
    assert t["lifecycle"] == "reviewed"
    # restating it as advisory does not loosen it
    assert not k.filter_rule(doc, "ord_hdr", "sts_cd <> 'X'", "x")["written"]
    assert t["knowledge"]["required_filters"][0]["enforcement"] == "required"


@pytest.mark.parametrize("expr", [
    "tot_amt > 0 AND NOT (sts_cd IN ('X', 'R'))", "ord_dt >= DATE '2024-01-01'",
    "main.ord_hdr.sts_cd IS NOT NULL", "STS_CD LIKE 'C%'", "starts_with(sts_cd, 'C')"])
def test_filter_accepts(doc, expr):
    assert k.filter_rule(doc, "ord_hdr", expr, "why")["written"]


@pytest.mark.parametrize("expr,says", [
    ("cust_mstr.seg_cd = 'A'", "another table"),
    ("cust_id IN (SELECT cust_id FROM cust_mstr)", "subquery"),
    ("nope = 1", "not a column"),
    ('sts_cd = "X"', "single quotes"),
    ("tot_amt", "not a condition"),
    ("tot_amt + 1", "not a condition"),
    ("sts_cd = 'X' AND tot_amt", "not a condition"),
    ("SUM(tot_amt) > 5", "aggregate"),
    ("sts_cd = :code", "parameter"),
    ("1 = 1", "no column"),
    ("DROP TABLE ord_hdr", "statement"),
    ("SELECT 1", "statement"),
    ("sts_cd = 'X'; DROP TABLE ord_hdr", "one expression"),
    ("sts_cd = ", "does not parse"),
    ("", "one expression"),
])
def test_filter_refuses(doc, expr, says):
    assert says in _refused(k.filter_rule(doc, "ord_hdr", expr, "why"))
    assert _table(doc, "ord_hdr")["knowledge"]["required_filters"] == []


def test_filter_is_tagged_only_when_the_dialect_matters(doc):
    doc["semantic_layer"]["warehouse"] = "bigquery:proj"
    k.filter_rule(doc, "ord_hdr", "`sts_cd` <> 'X'", "a")
    k.filter_rule(doc, "ord_hdr", "tot_amt > 0", "b")
    exprs = [f["expr"] for f in _table(doc, "ord_hdr")["knowledge"]["required_filters"]]
    assert exprs == [{"bigquery": "`sts_cd` <> 'X'"}, "tot_amt > 0"]


def test_a_required_filter_does_not_revive_a_deprecated_table(doc):
    _refused(k.filter_rule(doc, "ord_hdr_legacy", "amount > 0", "x", required=True))
    assert _table(doc, "ord_hdr_legacy")["lifecycle"] == "deprecated"


# ---------- deprecate, route ----------


def test_deprecate(doc):
    r = k.deprecate(doc, "cust_addr", "cust_mstr", "moved", "ana")
    assert r["cell"] == "reviewed"
    t = _table(doc, "cust_addr")
    assert t["lifecycle"] == "deprecated"
    assert t["deprecation"] == {"replacement": "cust_mstr", "reason": "moved"}
    assert k.deprecate(doc, "ord_hdr.tot_amt", "metrics/order_count", "x")["written"]
    assert _col(doc, "ord_hdr.tot_amt")["deprecation"]["replacement"] == "order_count"
    assert not k.deprecate(doc, "cust_addr", "cust_mstr", "moved")["written"]


@pytest.mark.parametrize("target,rep,says", [
    ("nope", "ord_hdr", "not in this document"), ("ord_ln", "nope", "must be a table"),
    ("ord_ln", "ord_ln", "itself"), ("ord_ln", "ord_hdr_legacy", "deprecated")])
def test_deprecate_refuses(doc, target, rep, says):
    assert says in _refused(k.deprecate(doc, target, rep, "x"))


def test_route(doc):
    routing = doc["semantic_layer"]["repo_knowledge"]["routing"]
    n = len(routing)
    r = k.route(doc, "daily sales", ["dly_sls_agg"], [("ord_ln", "line grain")], "ana")
    assert r["cell"] == "reviewed" and len(routing) == n + 1
    assert routing[-1]["use"] == ["dly_sls_agg"]
    assert routing[-1]["avoid"] == [{"table": "ord_ln", "reason": "line grain"}]
    assert routing[-1]["lifecycle"] == "reviewed" and _last(routing[-1])["by"] == "ana"
    k.route(doc, "Daily sales", ["ord_hdr"], [])           # one intent, one answer
    assert len(routing) == n + 1 and routing[-1]["use"] == ["ord_hdr"]
    assert "avoid" not in routing[-1] and "dly_sls_agg" in _last(routing[-1])["detail"]
    assert not k.route(doc, "daily sales", ["ord_hdr"], [])["written"]


@pytest.mark.parametrize("use,avoid,says", [
    (["nope"], [], "not in this document"), ([], [], "at least one"),
    (["ord_hdr"], [("ord_hdr", "x")], "both"), ([], [("ord_ln", "")], "say why"),
    (["ord_hdr_legacy"], [], "deprecated")])
def test_route_refuses(doc, use, avoid, says):
    assert says in _refused(k.route(doc, "i", use, avoid))


# ---------- fk, type ----------


def test_fk_writes_a_join_the_compiler_follows(doc):
    sl = doc["semantic_layer"]
    sl["relationships"] = [r for r in sl["relationships"]
                           if (r["from"]["table"], r["to"]["table"]) != ("ord_hdr", "sls_rep_dim")]
    tables = {t["name"]: t for t in sl["tables"]}
    c = _col(doc, "ord_hdr.rep_id")
    c.update(confidence=0.5, provenance=[
        {"signal": "inclusion_dependency", "detail": "REVIEW-QUEUED candidate -> x.y"}])
    r = k.fk(doc, "ord_hdr.rep_id", "sls_rep_dim.rep_id", "ana")
    assert r["cell"] == "reviewed" and r["where"] == "ord_hdr.rep_id"
    assert c["foreign_key"] == {"references": "sls_rep_dim.rep_id", "relationship": "many_to_one"}
    assert c["entity_role"] == "foreign_key" and c["lifecycle"] == "reviewed"
    assert "confidence" not in c and len(c["provenance"]) == 1
    assert "sls_rep_dim" in _join_paths(sl, tables, "ord_hdr")[0]
    assert not k.fk(doc, "ord_hdr.rep_id", "sls_rep_dim.rep_id")["written"]


def test_fk_replaces_the_join_from_the_same_column(doc):
    sl = doc["semantic_layer"]
    k.fk(doc, "sku_xref.prod_id", "prod_ref_legacy.prod_id") # refused: deprecated parent
    k.fk(doc, "ord_hdr.store_id", "whs_dim.whs_id")
    edges = {r["to"]["table"]: r.get("lifecycle") for r in sl["relationships"]
             if r["from"] == {"table": "ord_hdr", "columns": ["store_id"]}}
    assert edges == {"store_dim": "deprecated", "whs_dim": "reviewed"}


@pytest.mark.parametrize("target,ref", [
    ("ord_hdr", "cust_mstr.cust_id"), ("ord_hdr.cust_id", "cust_mstr"),
    ("ord_hdr.cust_id", "cust_mstr.nope"), ("ord_hdr.cust_id", "ord_hdr.cust_id"),
    ("ord_hdr.cust_id", "cust_mstr_legacy.cust_id")])
def test_fk_refuses(doc, target, ref):
    _refused(k.fk(doc, target, ref))


def test_type(doc):
    r = k.set_type(doc, "ord_hdr.sts_cd", "enum/dimension", "ana")
    c = _col(doc, "ord_hdr.sts_cd")
    assert r["cell"] == "reviewed" and c["semantic_type"] == "enum"
    assert c["lifecycle"] == "reviewed" and _last(c)["by"] == "ana"
    decided = review.decisions(doc)
    assert [(d.verdict, d.where, d.by) for d in decided] == [("set", "ord_hdr.sts_cd", "ana")]
    assert "semantic_type" in _refused(k.set_type(doc, "ord_hdr.sts_cd", "enum"))
    _refused(k.set_type(doc, "ord_hdr.sts_cd", "colour/dimension"))
    _refused(k.set_type(doc, "ord_hdr", "enum/dimension"))


def test_a_certified_object_stays_certified(doc):
    _table(doc, "ord_hdr")["lifecycle"] = "certified"
    k.filter_rule(doc, "ord_hdr", "sts_cd <> 'X'", "x", required=True)
    assert _table(doc, "ord_hdr")["lifecycle"] == "certified"


def test_notes_quoting_verdict_words_are_not_read_as_verdicts(doc):
    k.note(doc, "ord_hdr", "rejected orders were accepted twice")
    assert [d.verdict for d in review.decisions(doc)] == ["noted"]


# ---------- query ----------


def test_query(doc):
    sql = "SELECT SUM(tot_amt) FROM ord_hdr WHERE sts_cd <> 'X';\n"
    r = k.query(doc, "ord_hdr", "Revenue?", sql, "ana")
    assert r["cell"] == "reviewed" and r["written"]
    q = _table(doc, "ord_hdr")["knowledge"]["common_queries"][0]
    assert q["verified"] is True and q["verified_by"] == "ana" and q["source"] == "human"
    assert q["lifecycle"] == "reviewed" and q["verified_at"].endswith("+00:00")
    assert not k.query(doc, "ord_hdr", "revenue?", sql)["written"]
    k.query(doc, "ord_hdr", "Revenue?", "SELECT SUM(tot_amt) FROM ord_hdr")
    assert len(_table(doc, "ord_hdr")["knowledge"]["common_queries"]) == 1


@pytest.mark.parametrize("sql,says", [
    ("SELECT nope FROM ord_hdr", "own checks"), ("SELECT 1 FROM", "own checks"),
    ("DELETE FROM ord_hdr", "read-only SELECT"), ("SELECT dept_nm FROM dept_dim", "does not read"),
    (" ; ", "needed")])
def test_query_refuses(doc, sql, says):
    assert says in _refused(k.query(doc, "ord_hdr", "q", sql))
    assert "common_queries" not in _table(doc, "ord_hdr")["knowledge"]


# ---------- the command ----------


@pytest.fixture
def layer(tmp_path):
    p = tmp_path / "layer.yaml"
    shutil.copy(GOLD, p)
    return p


def test_cli_every_kind(layer, tmp_path, capsys):
    sql = tmp_path / "q.sql"
    sql.write_text("SELECT COUNT(*) FROM ord_ln")
    for args, cell in [
        (["note", "ord_ln", "a note"], "applied"),
        (["describe", "ord_ln.qty", "Units."], "applied"),
        (["synonym", "ord_ln", "lines,items"], "applied"),
        (["filter", "ord_ln", "--expr", "qty > 0", "--reason", "r"], "applied"),
        (["filter", "ord_hdr", "--expr", "sts_cd <> 'X'", "--required", "--reason", "r"],
         "reviewed"),
        (["route", "--intent", "lines", "--use", "ord_ln", "ord_hdr", "--avoid",
          "ord_hdr_legacy:old: very"], "reviewed"),
        (["fk", "web_evt.sess_id", "--references", "sub_evt.evt_id"], "reviewed"),
        (["type", "ord_hdr.sts_cd", "enum/dimension"], "reviewed"),
        (["query", "ord_ln", "--question", "How many lines?", "--sql", str(sql)], "reviewed"),
        (["deprecate", "cust_addr", "--replacement", "cust_mstr", "--reason", "r"], "reviewed"),
    ]:
        assert main(["annotate", str(layer), *args, "--by", "ana"]) == 0, args
        out = capsys.readouterr().out
        assert out.startswith(f"{cell}: {args[0]} on ") and out.count("\n") == 1
        assert out.endswith(f" -> {layer}\n")
        result = validate_document(load_document(layer))
        assert result.ok, (args, result.errors)
    avoid = load_document(layer)["semantic_layer"]["repo_knowledge"]["routing"][-1]["avoid"]
    assert avoid == [{"table": "ord_hdr_legacy", "reason": "old: very"}]


@pytest.mark.parametrize("before", [True, False])
def test_cli_json_and_by_in_either_position(layer, capsys, before):
    flags = ["--by", "ana", "--json"]
    kind = ["note", "ord_ln", "x"]
    assert main(["annotate", str(layer), *(flags + kind if before else kind + flags)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "written": True, "kind": "note", "cell": "applied", "where": "ord_ln", "reason": None,
        "document": str(layer)}
    assert _last(_table(load_document(layer), "ord_ln"))["by"] == "ana"


def test_cli_refusal_exits_one_and_leaves_the_file(layer, capsys):
    before = layer.read_bytes()
    assert main(["annotate", str(layer), "note", "nope", "x"]) == 1
    assert capsys.readouterr().out.startswith("refused: note on nope (")
    assert layer.read_bytes() == before


def test_cli_refuses_what_would_break_the_document(layer, capsys):
    before = layer.read_bytes()
    assert main(["annotate", str(layer), "type", "ord_hdr.tot_amt", "code/dimension"]) == 1
    assert "no longer validate" in capsys.readouterr().out
    assert layer.read_bytes() == before


def test_cli_missing_sql_file(layer, capsys):
    assert main(["annotate", str(layer), "query", "ord_ln", "--question", "q",
                 "--sql", "/no/such.sql"]) == 2
    assert "cannot read the SQL file" in capsys.readouterr().err
