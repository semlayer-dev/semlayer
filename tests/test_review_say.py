"""`review --say` puts a sentence on the tables a question covers, and decides nothing by itself."""

import copy
import json
from pathlib import Path

import pytest
import yaml

from semlayer import agent_query, agent_review, cli, review
from semlayer import session as sess
from semlayer.validate import load_yaml, validate_document

GOLD = Path(__file__).resolve().parent.parent / "fixtures" / "golds" / "messy_mart.yaml"
TEXT = "these are the Salesforce mirror; the names are stale, ask Dana"
CLAIM = "holds the display name of the row; grouped by (type name)"


def _name_col(name):
    return {"name": name, "sql_type": "VARCHAR", "semantic_type": "name",
            "entity_role": "dimension", "confidence": 0.65, "lifecycle": "inferred",
            "provenance": [{"signal": "naming", "detail": "name rule -> name"}]}


def _table(name, cols, **extra):
    key = {"name": "id", "sql_type": "INTEGER", "semantic_type": "identifier",
           "entity_role": "primary_key"}
    return {"name": name, "source": f"shop.{name}", "primary_key": ["id"],
            "columns": [key, *cols], **extra}


def _hist(name, reason="table_type: snapshot naming/flag (no validity columns)"):
    return _table(name, [], table_type="snapshot_scd2", confidence=0.35, lifecycle="inferred",
                  provenance=[{"signal": "naming", "detail": reason}])


def _layer(name, *tables, **extra):
    return {"semantic_layer": {"spec_version": "0.7.0", "name": name,
                               "warehouse": "duckdb:shop", "tables": list(tables), **extra}}


@pytest.fixture
def doc():
    return _layer("shop",
                  _table("dim_account", [_name_col("account_name"), _name_col("owner_name"),
                                         _name_col("parent_name")]),
                  _table("dim_store", [_name_col("store_name")], ai_context="Stores only.\n"),
                  _hist("orders_hist"), _hist("items_hist"))


def _asked(doc):
    return review.group(review.collect(doc), doc)[0]


def _question(doc, noun):
    return next(q for q in _asked(doc) if q.noun == noun)


def _tables(doc):
    return {t["name"]: t for t in doc["semantic_layer"]["tables"]}


def _said(table):
    return [p for p in table.get("provenance") or [] if "review --say" in p["detail"]]


def _valid(doc):
    result = validate_document(doc)
    assert result.ok, result.errors


# ---------------------------------------------------------------- the engine


def test_a_question_over_many_columns_writes_to_each_table_once(doc):
    q = _question(doc, "column")
    assert len(q.items) == 4
    review.set_author("ana")
    try:
        out = review.say(doc, q, TEXT)
    finally:
        review.set_author(None)
    assert out["tables"] == ["dim_account", "dim_store"]
    t = _tables(doc)
    assert t["dim_account"]["ai_context"] == f"[{CLAIM}] {TEXT}"
    assert t["dim_store"]["ai_context"] == f"Stores only.\n[{CLAIM}] {TEXT}"
    assert "ai_context" not in t["orders_hist"]
    [entry] = _said(t["dim_account"])
    assert entry["signal"] == "human" and entry["by"] == "ana" and entry["field"] == "ai_context"
    assert entry["detail"] == f"ai_context from review --say ({q.key})"
    [note] = doc["semantic_layer"]["review_notes"]
    assert note["surfaced"] is True and note["note"] == TEXT and note["question"] == q.key
    _valid(doc)


def test_saying_it_twice_writes_it_once(doc):
    q = _question(doc, "column")
    review.say(doc, q, TEXT)
    before = copy.deepcopy(doc)
    assert review.say(doc, q, f"  {TEXT}\n") == {"tables": [], "note": None}
    assert doc == before
    assert review.say(doc, q, "and one more thing")["tables"] == ["dim_account", "dim_store"]
    assert _tables(doc)["dim_account"]["ai_context"].count("\n") == 1


@pytest.mark.parametrize("noun", ["column", "table"])
def test_alone_it_leaves_the_question_open_under_the_same_key(doc, noun):
    """The key hashes the engine's reason, which a remark on the table must not become."""
    q = _question(doc, noun)
    keys = {x.key for x in _asked(doc)}
    review.say(doc, q, TEXT)
    assert {x.key for x in _asked(doc)} == keys
    again = _question(doc, noun)
    assert len(again.items) == len(q.items) and again.reason == q.reason
    assert [n["note"] for n in again.notes] == [TEXT]
    assert "review --say" not in "".join(i.evidence for i in again.items)
    assert review.decisions(doc) == []
    [open_] = review.undecided_says(doc)
    assert (open_.verdict, open_.where, open_.said) == ("noted", q.key, [TEXT])


@pytest.mark.parametrize("verdict", ["accept", "reject", "set:fact"])
def test_with_a_verdict_the_words_are_read_back_under_it(doc, verdict):
    q = _question(doc, "table")
    review.say(doc, q, TEXT)
    assert review.answer(doc, q, verdict) == 2
    rows = review.decisions(doc)
    assert len(rows) == 2 and all(r.said == [TEXT] and r.question == q.key for r in rows)
    assert q.key not in "".join(r.what for r in rows)
    assert review.undecided_says(doc) == []
    _valid(doc)


def test_a_later_verdict_still_finds_what_was_said_and_others_do_not(doc):
    review.say(doc, _question(doc, "column"), TEXT)
    doc = yaml.safe_load(yaml.safe_dump(doc))
    review.answer(doc, _question(doc, "column"), "accept")
    review.answer(doc, _question(doc, "table"), "reject")
    said = {d.where: d.said for d in review.decisions(doc)}
    assert said["dim_store.store_name"] == [TEXT]
    assert said["orders_hist"] == []


def test_an_excluded_object_gets_neither_the_verdict_nor_the_words(doc):
    q = _question(doc, "table")
    assert review.say(doc, q, TEXT, {"items_hist"})["tables"] == ["orders_hist"]
    assert review.check_say(doc, q, {"items_hist", "orders_hist"})


def test_a_metric_question_writes_to_its_base_table():
    doc = _layer("shop", _table("dim_store", [_name_col("store_name")], table_type="dimension"),
                 metrics=[{"name": "stores", "agg": "count", "measure": "dim_store.id",
                           "lifecycle": "inferred"}])
    q = _question(doc, "metric")
    assert review.say(doc, q, TEXT)["tables"] == ["dim_store"]
    review.answer(doc, q, "reject")
    assert [d.said for d in review.decisions(doc)] == [[TEXT]]


def test_a_tier_line_writes_to_every_table_in_the_tier():
    tier = {"modeling": "inventory_only", "tier": {"value": "raw", "source": "config"}}
    doc = _layer("shop", _table("raw_a", [], **tier), _table("raw_b", [], **tier))
    q = review.group(review.collect(doc), doc)[1][0]
    assert review.say(doc, q, TEXT)["tables"] == ["raw_a", "raw_b"]


def test_a_long_claim_is_cut(doc):
    q = _question(doc, "table")
    assert len(q.what) > 80
    review.say(doc, q, TEXT)
    claim = _tables(doc)["orders_hist"]["ai_context"][1:].split("] ")[0]
    assert len(claim) <= 80 and claim.endswith("…")


# ------------------------------------------------------------------ the CLI


def _review(capsys, *args):
    code = cli.main(["review", *map(str, args)])
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.fixture
def layer(tmp_path):
    p = tmp_path / "layer.yaml"
    p.write_text(GOLD.read_text())
    return p


def _first(capsys, layer, *flags):
    return json.loads(_review(capsys, layer, *flags, "--list", "--json")[1])["questions"][0]


def test_cli_say_then_verdict_round_trip(layer, capsys):
    q = _first(capsys, layer)
    table = q["objects"][0]["table"]
    code, out, _ = _review(capsys, layer, "--say", f"{q['key']}=codes come = from the app",
                           "--by", "ana")
    assert code == 0 and "ai_context of 1 table(s)" in out
    doc = load_yaml(layer.read_text())
    assert _tables(doc)[table]["ai_context"].endswith("] codes come = from the app")
    _valid(doc)

    same = _first(capsys, layer)
    assert same["key"] == q["key"] and same["notes"][0]["surfaced"] is True
    out = _review(capsys, layer, "--decisions")[1]
    assert "no verdict" in out and "  said: codes come = from the app\n" in out
    assert "0 decisions" in out
    [row] = json.loads(_review(capsys, layer, "--decisions", "--json")[1])
    assert row["verdict"] == "noted" and row["said"] == ["codes come = from the app"]

    code, out, _ = _review(capsys, layer, "--answer", f"{q['key']}=accept",
                           "--say", f"{q['key']}=checked with the app team", "--by", "ana")
    assert code == 0 and "accepted question 1" in out
    out = _review(capsys, layer, "--decisions")[1]
    assert "no verdict" not in out and "1 decisions: 1 accepted" in out
    lines = out.splitlines()
    at = next(i for i, x in enumerate(lines) if x.startswith("  accepted"))
    assert lines[at + 1:at + 3] == ["  said: codes come = from the app",
                                    "  said: checked with the app team"]
    [row] = json.loads(_review(capsys, layer, "--decisions", "--json")[1])
    assert row["verdict"] == "accepted" and len(row["said"]) == 2
    _valid(load_yaml(layer.read_text()))


@pytest.mark.parametrize("bad", ["{key}=", "{key}", "q-00000000=text"])
def test_cli_a_bad_say_changes_nothing(layer, capsys, bad):
    key = _first(capsys, layer)["key"]
    before = layer.read_text()
    code, _, _ = _review(capsys, layer, "--answer", f"{key}=accept", "--say",
                         bad.format(key=key))
    assert code != 0 and layer.read_text() == before


def test_cli_flags_the_event(layer, capsys, monkeypatch):
    from semlayer import telemetry
    noted = {}
    monkeypatch.setattr(telemetry, "note", lambda **kw: noted.update(kw))
    key = _first(capsys, layer)["key"]
    assert "say" not in noted["flags"]
    _review(capsys, layer, "--say", f"{key}=a private sentence")
    assert "say" in noted["flags"] and "a private sentence" not in str(noted)


# ------------------------------------------------------------------- a set


@pytest.fixture
def hub(tmp_path):
    """Two members sharing a column question; finance also has a conflict of its own."""
    fin = _table("dim_center", [_name_col("center_name")],
                 conflicts=[{"between": ["naming", "statistic"], "detail": "two readings"}])
    (tmp_path / "finance.yaml").write_text(yaml.safe_dump(_layer("finance", fin)))
    (tmp_path / "sales.yaml").write_text(yaml.safe_dump(
        _layer("sales", _table("dim_area", [_name_col("area_name")]))))
    seam = {"name": "center_area", "from": {"table": "finance/dim_center", "columns": ["id"]},
            "to": {"table": "sales/dim_area", "columns": ["id"]}, "cardinality": "many_to_one",
            "confidence": 0.5, "lifecycle": "inferred"}
    p = tmp_path / "acme.yaml"
    p.write_text(yaml.safe_dump({"semantic_layer": {
        "spec_version": "0.7.0", "name": "acme", "relationships": [seam],
        "members": [{"name": n, "path": f"{n}.yaml"} for n in ("finance", "sales")]}}))
    return p


def _member(hub, name):
    return load_yaml((hub.parent / f"{name}.yaml").read_text())


def _on_set(capsys, hub, kind):
    qs = json.loads(_review(capsys, hub, "--members", "--list", "--json")[1])["questions"]
    return next(q for q in qs if q["kind"] == kind)


def test_on_a_set_the_words_go_into_the_member_files(hub, capsys):
    q = _on_set(capsys, hub, "low_confidence")
    code, out, _ = _review(capsys, hub, "--members", "--say", f"{q['key']}={TEXT}")
    assert code == 0 and "2 table(s)" in out
    for name, table in (("finance", "dim_center"), ("sales", "dim_area")):
        m = _member(hub, name)
        assert _tables(m)[table]["ai_context"] == f"[{CLAIM}] {TEXT}"
        assert m["semantic_layer"]["review_notes"][0]["about"].startswith("1 column(s)")
        _valid(m)
    assert "review_notes" not in load_yaml(hub.read_text())["semantic_layer"]
    assert _on_set(capsys, hub, "low_confidence")["notes"][0]["note"] == TEXT


def test_a_member_reads_back_what_was_said_from_the_hub_under_its_own_key(hub, capsys):
    """A conflict's key hashes its address, which differs between the hub and the member."""
    q = _on_set(capsys, hub, "conflict")
    _review(capsys, hub, "--members", "--say", f"{q['key']}={TEXT}")
    mine = next(x for x in _asked(_member(hub, "finance")) if x.kind == "conflict")
    assert mine.key != q["key"] and [n["note"] for n in mine.notes] == [TEXT]
    assert [n["note"] for n in _on_set(capsys, hub, "conflict")["notes"]] == [TEXT]
    _review(capsys, hub, "--members", "--answer", f"{q['key']}=accept")
    assert [d.said for d in review.decisions(_member(hub, "finance"))] == [[TEXT]]


def test_a_seam_question_needs_the_member_file_for_its_table(hub, capsys):
    q = json.loads(_review(capsys, hub, "--list", "--json")[1])["questions"][0]
    assert q["kind"] == "seam_edge"
    before = hub.read_text()
    code, out, err = _review(capsys, hub, "--say", f"{q['key']}={TEXT}")
    assert code != 0 and "--members" in out + err and hub.read_text() == before
    code, _, _ = _review(capsys, hub, "--members", "--say", f"{q['key']}={TEXT}",
                         "--answer", f"{q['key']}=reject")
    assert code == 0 and TEXT in _tables(_member(hub, "finance"))["dim_center"]["ai_context"]
    out = _review(capsys, hub, "--members", "--decisions")[1]
    assert out.count("said:") == 1 and "no verdict" not in out
    assert f"  said: {TEXT}" in _review(capsys, hub, "--decisions")[1]


def test_a_verdict_on_a_members_metric_reaches_the_member_file(tmp_path, capsys):
    metric = {"name": "stores", "agg": "count", "measure": "dim_store.id", "lifecycle": "inferred"}
    (tmp_path / "sales.yaml").write_text(yaml.safe_dump(_layer(
        "sales", _table("dim_store", [], table_type="dimension"), metrics=[metric])))
    hub = tmp_path / "acme.yaml"
    hub.write_text(yaml.safe_dump({"semantic_layer": {
        "spec_version": "0.7.0", "name": "acme",
        "members": [{"name": "sales", "path": "sales.yaml"}]}}))
    key = _on_set(capsys, hub, "metric_plausibility")["key"]
    _review(capsys, hub, "--members", "--answer", f"{key}=accept", "--say", f"{key}={TEXT}")
    m = _member(hub, "sales")
    assert m["semantic_layer"]["metrics"][0]["lifecycle"] == "reviewed"
    assert [d.said for d in review.decisions(m)] == [[TEXT]]


# ----------------------------------------------------------- from a session


@pytest.fixture
def server(layer):
    from semlayer import mcp_server
    s = sess.Session()
    s.doc, s.layer_path = sess.load_document(layer), layer
    srv = mcp_server.build_server(s)

    def call(tool, **args):
        import asyncio
        out = asyncio.run(srv.call_tool(tool, args))
        blocks = out[0] if isinstance(out, tuple) else getattr(out, "content", out)
        return json.loads(blocks[0].text)
    return call


def test_mcp_say_with_no_verdict_leaves_the_question_open_and_is_saved(server, layer):
    q = server("review_questions")["questions"][0]
    out = server("review_answer", key=q["key"], verdict="", decided_by="person", by="ana", say=TEXT)
    assert out["recorded"] is False and len(out["said_on"]) == 1
    assert out["written_to"] == str(layer)
    saved = load_yaml(layer.read_text())
    assert TEXT in _tables(saved)[out["said_on"][0]]["ai_context"]
    [note] = server("review_question", key=q["key"])["notes"]
    assert note["surfaced"] is True and note["signal"] == "human"
    assert TEXT in json.dumps(server("table_detail", name=out["said_on"][0]))


def test_mcp_an_agent_may_say_what_it_may_not_accept(server):
    q = next(x for x in server("review_questions")["questions"] if x["gates_behaviour"])
    out = server("review_answer", key=q["key"], verdict="accept", decided_by="agent",
                 by="claude-code/opus", say=TEXT)
    assert out["recorded"] is False and out["said_on"]
    out = server("review_answer", key=q["key"], verdict="accept", decided_by="person", by="ana")
    assert out["recorded"] is True
    done = server("review_decisions")
    assert done["decided"] == 1 and done["decisions"][0]["said"] == [TEXT]


def test_an_agents_words_are_not_listed_as_a_verdict_an_answer_rests_on(doc):
    q = _question(doc, "column")
    out = agent_review.answer(doc, q.key, "", "agent", by="claude-code/opus", say=TEXT)
    assert out["said_on"]
    rests_on = agent_query.assumptions(doc, ["dim_account", "dim_store"])
    assert "agent_verdict" not in {a["kind"] for a in rests_on}


def test_words_are_not_kept_when_nobody_is_named_as_the_speaker(doc):
    out = agent_review.answer(doc, _question(doc, "column").key, "accept", "someone", say=TEXT)
    assert out["recorded"] is False and "said_on" not in out
    assert "review_notes" not in doc["semantic_layer"]
