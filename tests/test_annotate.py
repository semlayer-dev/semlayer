"""Documents read into a layer that already exists.

The assertions that matter: a document fills gaps and never overwrites, what
would change a query's answer comes back instead of being written, and reading
the same document twice changes nothing the second time.
"""

import copy
import json
import shutil
from pathlib import Path

import pytest

from semlayer.annotate import AnnotateReport, annotate, parse_reply, render, sections_naming
from semlayer.cli import main
from semlayer.context import ContextBundle, load_context, parse_dictionary
from semlayer.errors import LLMError
from semlayer.llm.provider import CassetteMiss
from semlayer.validate import load_document, validate_document

OSS = Path(__file__).resolve().parent.parent
GOLD = OSS / "fixtures" / "golds" / "messy_mart.yaml"
CTX = OSS / "fixtures" / "context"


def _doc():
    return {"semantic_layer": {"spec_version": "0.1.0", "name": "shop", "tables": [
        {"name": "orders", "source": "main.orders", "lifecycle": "inferred", "columns": [
            {"name": "id", "sql_type": "INTEGER", "description": "Order key.",
             "semantic_type": "identifier", "entity_role": "primary_key",
             "confidence": 0.95, "lifecycle": "inferred"},
            {"name": "sts", "sql_type": "VARCHAR", "semantic_type": "free_text",
             "entity_role": "dimension", "confidence": 0.5, "lifecycle": "inferred",
             "enum_values": [
                 {"value": "C", "meaning": "closed?", "decode_source": "llm_guess"},
                 {"value": "X", "meaning": "Cancelled", "decode_source": "dictionary_join"}]},
            {"name": "amt", "sql_type": "DECIMAL", "semantic_type": "monetary_value",
             "entity_role": "measure", "confidence": 0.9, "lifecycle": "inferred",
             "aggregations": {"allowed": ["sum"], "default": "sum"}},
            {"name": "blob", "sql_type": "VARCHAR"}]},
        {"name": "shops", "source": "main.shops", "columns": [
            {"name": "id", "sql_type": "INTEGER"}, {"name": "sts", "sql_type": "VARCHAR"}]},
    ]}}


def _table(doc, name="orders"):
    return next(t for t in doc["semantic_layer"]["tables"] if t["name"] == name)


def _col(doc, name, table="orders"):
    return next(c for c in _table(doc, table)["columns"] if c["name"] == name)


def _dict(text):
    return ContextBundle(dictionary=parse_dictionary("dd.csv", text))


def _prose(tmp_path, text, name="handbook.md"):
    (tmp_path / name).write_text(text)
    return load_context([str(tmp_path / name)])


def _valid(doc):
    r = validate_document(doc)
    assert r.ok, r.errors


class Stub:
    model = "stub"

    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def complete(self, system, user, max_tokens=1500):
        self.calls.append(json.loads(user))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply if isinstance(self.reply, str) else json.dumps(self.reply)


# ---------- dictionaries ----------


def test_dictionary_descriptions_only_where_none():
    doc = _doc()
    r = annotate(doc, _dict("table,column,description\norders,id,Overwrite me\n"
                            "orders,blob,Raw payload\nnope,zzz,Nothing\n"))
    assert _col(doc, "id")["description"] == "Order key."
    assert "provenance" not in _col(doc, "id")       # nothing was seeded, so nothing says so
    assert _col(doc, "blob")["description"] == "Raw payload"
    assert _col(doc, "blob")["provenance"][0]["signal"] == "docs"
    assert "dd.csv" in _col(doc, "blob")["provenance"][0]["detail"]
    assert r.descriptions == ["orders.blob"]
    assert (r.dictionary_rows, r.dictionary_rows_unmatched) == (3, 1)
    _valid(doc)


def test_dictionary_without_a_type_column_is_unchanged():
    e = parse_dictionary("dd.csv", "table,column,description\norders,id,Key\n")[0]
    assert e.semantic_type is None


def test_semantic_type_header_wins_over_type():
    e = parse_dictionary("dd.csv", "column,type,description,semantic_type\nid,INT,Key,identifier\n")
    assert e[0].semantic_type == "identifier"


@pytest.mark.parametrize("value,st,role", [
    ("status_code", "status_code", "dimension"),
    ("STATUS_CODE/dimension", "status_code", "dimension"),
])
def test_type_applied_below_the_threshold(value, st, role):
    doc = _doc()
    r = annotate(doc, _dict(f"table,column,type,description\norders,sts,{value},Status\n"))
    c = _col(doc, "sts")
    assert (c["semantic_type"], c["entity_role"]) == (st, role)
    assert c["confidence"] < 0.7 and c["lifecycle"] == "inferred"
    assert any(p["signal"] == "docs" and "semantic_type" in p["detail"] and p["date"]
               for p in c["provenance"])
    assert len(r.types_applied) == 1
    _valid(doc)


def test_type_applied_where_there_was_none():
    doc = _doc()
    annotate(doc, _dict("table,column,type,description\norders,blob,json_object,Payload\n"))
    assert _col(doc, "blob")["semantic_type"] == "json_object"
    _valid(doc)


def test_type_corroborated_leaves_the_claim():
    doc = _doc()
    r = annotate(doc, _dict("table,column,type,description\norders,amt,monetary_value,Total\n"))
    assert r.types_corroborated == ["orders.amt"] and not r.types_applied
    assert _col(doc, "amt")["confidence"] == 0.9


def test_type_conflict_above_the_threshold_keeps_the_layer():
    doc = _doc()
    r = annotate(doc, _dict("table,column,type,description\norders,amt,quantity,Units\n"))
    c = _col(doc, "amt")
    assert c["semantic_type"] == "monetary_value"
    assert c["conflicts"][0]["between"] == ["docs", "statistic"]
    assert len(r.types_conflicted) == 1
    _valid(doc)


@pytest.mark.parametrize("patch", [
    {"lifecycle": "reviewed"},                       # accepted, old low estimate still there
    {"foreign_key": {"references": "shops.id"}, "entity_role": "foreign_key"},
])
def test_a_settled_or_joined_column_is_not_retyped(patch):
    doc = _doc()
    _col(doc, "sts").update(patch)
    r = annotate(doc, _dict("table,column,type,description\norders,sts,code/dimension,S\n"))
    assert _col(doc, "sts")["semantic_type"] == "free_text"
    assert r.types_conflicted and not r.types_applied


def test_a_measure_a_metric_uses_is_not_retyped():
    doc = _doc()
    _col(doc, "amt")["confidence"] = 0.4
    doc["semantic_layer"]["metrics"] = [{"name": "rev", "type": "simple", "measure": "orders.amt"}]
    r = annotate(doc, _dict("table,column,type,description\norders,amt,code/dimension,S\n"))
    assert r.types_conflicted and _col(doc, "amt")["entity_role"] == "measure"
    _valid(doc)


def test_sql_types_are_refused_with_the_vocabulary():
    doc = _doc()
    before = copy.deepcopy(_col(doc, "sts"))
    r = annotate(doc, _dict("table,column,type,description\norders,sts,VARCHAR(20),S\n"))
    assert r.types_refused == [{"where": "orders.sts", "value": "varchar(20)", "source": "dd.csv"}]
    assert _col(doc, "sts")["semantic_type"] == before["semantic_type"]
    text = render(r, used_llm=False)
    assert "monetary_value" in text and "foreign_key" in text


# ---------- deterministic prose ----------


def test_decode_confirmed_and_conflicted(tmp_path):
    doc = _doc()
    r = annotate(doc, _prose(tmp_path, "# orders\n`sts` values: C = Completed, X = Refunded."))
    values = {e["value"]: e for e in _col(doc, "sts")["enum_values"]}
    assert (values["C"]["meaning"], values["C"]["decode_source"]) == ("Completed", "docs")
    assert values["X"]["meaning"] == "Cancelled"
    assert r.decodes_confirmed == ["orders.sts"] and len(r.decodes_conflicted) == 1
    _valid(doc)


def test_ratio_declared(tmp_path):
    doc = _doc()
    r = annotate(doc, _prose(tmp_path, "# Metrics\naov = orders.amt / orders.id"))
    assert r.ratios_declared == ["aov"]
    _valid(doc)


def test_real_fixtures_and_a_second_reading_is_a_no_op():
    doc = load_document(GOLD)
    bundle = load_context([str(CTX)])
    first = annotate(doc, bundle)
    assert first.written and first.sections["ord_hdr"] == 1
    assert any("X=Refunded" in x for x in first.decodes_conflicted)
    _valid(doc)
    after = copy.deepcopy(doc)
    second = annotate(doc, bundle)
    assert not second.written and doc == after
    assert "nothing written" in render(second, used_llm=False)


# ---------- with a model ----------

REPLY = {"description": "One row per order.", "columns": {"blob": "The raw payload.", "id": "No."},
         "usage_notes": ["Books close on the 5th.", "books close on  the 5th.", "n" * 400],
         "statements": [{"kind": "filter", "text": "Exclude cancelled orders."},
                        {"kind": "nonsense", "text": "Something."}, "junk"]}


def test_llm_writes_prose_and_returns_statements(tmp_path):
    doc = _doc()
    llm = Stub("```json\n" + json.dumps(REPLY) + "\n```")
    r = annotate(doc, _prose(tmp_path, "# orders\nThe blob is raw. sts matters."), llm, "ana")
    t = _table(doc)
    assert t["description"] == "One row per order."
    assert _col(doc, "blob")["description"] == "The raw payload."
    assert _col(doc, "id")["description"] == "Order key."
    notes = t["knowledge"]["usage_notes"]
    assert len(notes) == 2 and len(notes[1]) == 220
    assert r.notes_truncated == ["orders"]
    assert "required_filters" not in t["knowledge"]
    assert r.unplaced == [
        {"table": "orders", "kind": "filter", "text": "Exclude cancelled orders.",
         "source": "handbook.md", "reason": "the documents do not settle a condition over "
                                            "this table's columns"},
        {"table": "orders", "kind": "other", "text": "Something.", "source": "handbook.md",
         "reason": "it is not a filter, a deprecation or a route"}]
    details = {p["detail"]: p for p in t["provenance"]}
    assert set(details) == {"description from handbook.md", "usage_notes from handbook.md"}
    assert all(p["by"] == "ana" and p["date"] for p in details.values())
    assert {p["field"] for p in details.values()} == {"description", "usage_notes"}
    _valid(doc)


def test_one_call_per_table_named_not_per_shared_column(tmp_path):
    doc = _doc()
    llm = Stub({"description": None})
    annotate(doc, _prose(tmp_path, "# orders\nsts is a status; id is a key."), llm)
    assert [c["table"] for c in llm.calls] == ["orders"]      # shops has `sts` and `id` too
    assert [c["name"] for c in llm.calls[0]["columns_without_description"]] == ["sts"]


def test_table_name_matches_whole_words_and_schema_qualified_names(tmp_path):
    chunks = _prose(tmp_path, "reorders are separate; see finance.orders").chunks
    assert sections_naming(chunks, "finance.orders")
    assert not sections_naming(_prose(tmp_path, "reorders only", "b.md").chunks, "orders")
    doc = _doc()
    _table(doc)["name"] = "finance.orders"
    llm = Stub({"usage_notes": ["x"]})
    assert annotate(doc, ContextBundle(chunks=chunks), llm).notes == ["finance.orders"]


def test_note_limit_is_reported(tmp_path):
    doc = _doc()
    _table(doc)["knowledge"] = {"usage_notes": [f"n{i}" for i in range(10)]}
    r = annotate(doc, _prose(tmp_path, "# orders\ntext"), Stub({"usage_notes": ["one more"]}))
    assert len(_table(doc)["knowledge"]["usage_notes"]) == 10
    assert r.notes_over_limit == ["orders: one more"]


@pytest.mark.parametrize("reply", ["not json", "{broken", "[1, 2]", LLMError("rate limited")])
def test_an_unusable_reply_is_recorded_and_the_rest_continues(tmp_path, reply):
    doc = _doc()
    bundle = _prose(tmp_path, "# orders and shops\n`sts`: C = Completed")
    r = annotate(doc, bundle, Stub(reply))
    assert [f["table"] for f in r.failed] == ["orders", "shops"]
    assert r.decodes_confirmed                          # the deterministic pass still counted


def test_wrongly_typed_fields_are_ignored(tmp_path):
    doc = _doc()
    r = annotate(doc, _prose(tmp_path, "# orders\ntext"), Stub(
        {"description": 4, "columns": ["a"], "usage_notes": "x", "statements": {"a": 1}}))
    assert not r.written and not r.failed


def test_no_key_is_an_error_not_a_failure_per_table(tmp_path):
    with pytest.raises(CassetteMiss):
        annotate(_doc(), _prose(tmp_path, "# orders\ntext"), Stub(CassetteMiss("no key")))


def test_parse_reply():
    assert parse_reply('Here: {"a": 1} ok') == {"a": 1}
    assert parse_reply("nothing") is None


def test_nothing_matched_says_so():
    assert "nothing in these documents" in render(AnnotateReport(), used_llm=False)


# ---------- the command ----------


@pytest.fixture
def layer(tmp_path):
    p = tmp_path / "layer.yaml"
    shutil.copy(GOLD, p)
    return p


def test_cli_round_trip(layer, capsys):
    assert main(["annotate", str(layer), "--context", str(CTX), "--no-llm", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["written"] and out["matched"]
    assert set(out) >= {"sections", "dictionary_rows", "descriptions", "decodes_confirmed",
                        "decodes_conflicted", "ratios_declared", "types_applied",
                        "types_corroborated", "types_conflicted", "types_refused", "notes",
                        "notes_truncated", "unplaced", "failed"}
    doc = load_document(layer)
    _valid(doc)
    assert _col(doc, "dept_cd", "dept_dim")["description"].startswith("Two-letter")


def test_cli_uses_the_provider_unless_told_not_to(layer, tmp_path, capsys, monkeypatch):
    stub = Stub({"usage_notes": ["Loaded nightly."]})
    stub.spend_summary = "stub"
    monkeypatch.setattr("semlayer.llm.provider.AnthropicProvider", lambda **kw: stub)
    (tmp_path / "a.md").write_text("# ord_hdr\ntext")
    args = ["annotate", str(layer), "--context", str(tmp_path / "a.md")]
    assert main([*args, "--no-llm"]) == 0 and not stub.calls
    assert main(args) == 0 and len(stub.calls) == 1
    assert "Loaded nightly." in _table(load_document(layer), "ord_hdr")["knowledge"]["usage_notes"]


def test_cli_nothing_matched_exits_zero_and_leaves_the_file(layer, tmp_path, capsys):
    (tmp_path / "a.md").write_text("# Lunch\nThe canteen opens at noon.")
    before = layer.read_bytes()
    assert main(["annotate", str(layer), "--context", str(tmp_path / "a.md"), "--no-llm"]) == 0
    assert "nothing in these documents" in capsys.readouterr().out
    assert layer.read_bytes() == before


def test_cli_refuses_a_hub(tmp_path, layer, capsys):
    hub = tmp_path / "hub.yaml"
    hub.write_text("semantic_layer:\n  spec_version: 0.6.0\n  name: hub\n  members:\n"
                   "  - {name: messy_mart, path: layer.yaml}\n")
    before = hub.read_bytes()
    assert main(["annotate", str(hub), "note", "messy_mart/ord_hdr", "x"]) == 2
    assert "hub" in capsys.readouterr().err and hub.read_bytes() == before


@pytest.mark.parametrize("extra", [[], ["--context", "x.md", "--no-llm", "note", "t", "x"]])
def test_cli_needs_exactly_one_form(layer, extra):
    # a kind after --context is read as another path, which does not exist
    assert main(["annotate", str(layer), *extra]) == 2


def test_cli_telemetry_carries_buckets_and_no_names(layer, tmp_path, monkeypatch):
    from semlayer import telemetry
    sent = []
    monkeypatch.setattr(telemetry, "note", lambda **kw: sent.append(kw))
    main(["annotate", str(layer), "note", "ord_hdr", "secret text"])
    from semlayer.telemetry_schema import serialize
    merged = {k: v for kw in sent for k, v in kw.items() if v is not None}
    out = serialize({**merged, "command": "annotate"})
    assert out["command"] == "annotate" and out["tables"] == "21_50" and out["llm"] == "none"
    assert "secret" not in json.dumps(out) and "ord_hdr" not in json.dumps(out)
