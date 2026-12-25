"""The whole trip: an engineer's layer, an analyst's notes, and back again.

The analyst has a file they can read and nothing else: no warehouse, no model
key. Everything they write must still reach the engineer's next layer.
"""

import contextlib
import json
import shutil
from pathlib import Path

import pytest

from semlayer import overlay
from semlayer.cli import main
from semlayer.pipeline import infer, open_source_from_uri
from semlayer.session import Session, save_document
from semlayer.validate import load_document, validate_document

CONTEXT = Path(__file__).resolve().parent.parent / "fixtures" / "context"
BUILT = CONTEXT.parent / "build" / "messy_mart.duckdb"
HANDBOOK = """# Reporting

## ord_hdr.sts_cd

`ord_hdr.sts_cd` values: P = Pending review, C = Complete, X = Cancelled.
"""
# every way a shell can hold a warehouse
CONNECTION_ENV = ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER", "SNOWFLAKE_PASSWORD",
                  "SNOWFLAKE_DATABASE", "DATABASE_URL", "PGHOST", "PGUSER", "PGPASSWORD",
                  "PGDATABASE", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT",
                  "ANTHROPIC_API_KEY")


@pytest.fixture(scope="module")
def first_layer():
    """What the engineer's first run produces, inferred once for the module."""
    if not BUILT.is_file():
        pytest.skip("fixtures not built: python fixtures/build.py messy_mart")
    return infer(open_source_from_uri(f"duckdb:{BUILT}"), llm=None)


@pytest.fixture
def team(tmp_path, monkeypatch, first_layer):
    """The engineer's warehouse and first layer, with both people's homes under tmp."""
    monkeypatch.setenv("SEMLAYER_HOME", str(tmp_path / "engineer-home"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.chdir(tmp_path)
    warehouse, layer = tmp_path / "messy_mart.duckdb", tmp_path / "layer.yaml"
    shutil.copy(BUILT, warehouse)
    save_document(layer, first_layer)
    return warehouse, layer


@pytest.fixture
def as_analyst(team, tmp_path, monkeypatch):
    """The analyst's shell: the layer, no way to a warehouse, a tripwire on the model client."""
    warehouse, layer = team

    def built(self, *a, **kw):
        raise AssertionError("a model client was constructed")

    @contextlib.contextmanager
    def shell():
        away, before = tmp_path / "away.duckdb", layer.read_bytes()
        warehouse.rename(away)
        with monkeypatch.context() as m:
            m.setenv("SEMLAYER_HOME", str(tmp_path / "analyst-home"))
            for name in CONNECTION_ENV:
                m.delenv(name, raising=False)
            m.setenv("ANTHROPIC_API_KEY", "")
            m.setattr("semlayer.llm.provider.AnthropicProvider.__init__", built)
            yield layer
        away.rename(warehouse)
        assert layer.read_bytes() == before     # the shared file was only ever read

    return shell


def _table(doc, name):
    return next(t for t in doc["semantic_layer"]["tables"] if t["name"] == name)


def _handbook(tmp_path):
    (tmp_path / "handbook.md").write_text(HANDBOOK)
    return str(tmp_path / "handbook.md")


def _send(tmp_path):
    """The analyst's file, copied to where the engineer can open it."""
    mine = overlay.default_path("messy_mart")
    assert tmp_path / "analyst-home" in mine.parents
    return shutil.copy(mine, tmp_path / "alice.yaml")


def _reinfer(team):
    warehouse, layer = team
    assert main(["infer", f"duckdb:{warehouse}", "--no-llm", "--into", str(layer)]) == 0


def _promote(layer, sent, capsys):
    capsys.readouterr()
    assert main(["promote", str(layer), "--from", str(sent), "--json"]) == 0
    return json.loads(capsys.readouterr().out)


def _prose_missing(obj, row, where):
    """The words of one row that its object in the layer does not have."""
    lost = [f"{where}: {key}" for key in ("description", "ai_context")
            if row.get(key) and row[key] not in (obj.get(key) or "")]
    lost += [f"{where}: {s}" for s in row.get("synonyms") or []
             if s not in (obj.get("synonyms") or [])]
    return lost


def _missing(doc, annotations):
    """Everything in the annotations that is not in the layer, by where it should be."""
    sl, sa = doc["semantic_layer"], annotations["semantic_annotations"]
    lost = []
    for row in sa.get("tables") or []:
        t, kn = _table(doc, row["ref"]), _table(doc, row["ref"]).get("knowledge") or {}
        lost += _prose_missing(t, row, row["ref"])
        lost += [n for n in row.get("usage_notes") or [] if n not in kn.get("usage_notes", [])]
        held = [(f["expr"], f["enforcement"], f.get("reason"))
                for f in kn.get("required_filters", [])]
        lost += [f["expr"] for f in row.get("advisory_filters") or []
                 if (f["expr"], "advisory", f.get("reason")) not in held]
        asked = [(q["question"], q["sql"]) for q in kn.get("common_queries", [])]
        lost += [q["question"] for q in row.get("common_queries") or []
                 if (q["question"], q["sql"]) not in asked]
        columns = {c["name"]: c for c in t["columns"]}
        for c in row.get("columns") or []:
            lost += _prose_missing(columns[c["ref"]], c, f"{row['ref']}.{c['ref']}")
    routes = {r["intent"]: r["use"] for r in sl["repo_knowledge"]["routing"]}
    lost += [r["intent"] for r in sa.get("routing") or []
             if not set(r["use"]) <= set(routes.get(r["intent"], []))]
    return lost + [p["id"] for p in sa.get("proposals") or [] if p not in sl["proposals"]]


def test_from_the_command_line(team, as_analyst, tmp_path, capsys):
    def say(*args):
        assert main(["annotate", str(layer), *args, "--by", "alice", "--private"]) == 0

    count = tmp_path / "count.sql"
    count.write_text("SELECT count(*) FROM ord_hdr")
    with as_analyst() as layer:
        say("--context", str(CONTEXT / "messy_mart_dictionary.csv"),
            str(CONTEXT / "messy_mart_wiki.md"), _handbook(tmp_path), "--no-llm")
        say("note", "ord_hdr", "Finance closes the books on the 5th.")
        say("describe", "store_dim", "Physical stores.")
        say("synonym", "ord_hdr", "order book")
        say("filter", "ord_hdr", "--expr", "src_sys_id <> 'LEGACY'",
            "--reason", "Dates on migrated orders are approximate.")
        say("query", "ord_hdr", "--question", "How many orders?",
            "--sql", str(count))
        say("route", "--intent", "month-end close", "--use", "mth_cust_agg")
        say("filter", "ord_hdr", "--expr", "sts_cd <> 'P'", "--required",
            "--reason", "Pending orders are not revenue.")
        sent = _send(tmp_path)
    capsys.readouterr()

    wrote = load_document(sent)
    sa = wrote["semantic_annotations"]
    assert {"ord_hdr", "store_dim", "dept_dim", "cust_addr", "etl_log"} <= {
        t["ref"] for t in sa["tables"]}
    assert "required_filter" in {p["kind"] for p in sa["proposals"]}
    assert len(_missing(load_document(team[1]), {"semantic_annotations": {
        **sa, "proposals": []}})) > 5           # none of it was there before

    _reinfer(team)
    report = _promote(team[1], sent, capsys)
    assert report["base_missing"] == [] and report["skipped"] == []
    doc = load_document(team[1])
    assert _missing(doc, wrote) == []
    assert validate_document(doc).errors == []
    signed = [p for p in _table(doc, "ord_hdr")["provenance"] if p.get("field")]
    assert signed and {p["by"] for p in signed} == {"alice"}
    # and it is still there after the next scheduled run
    _reinfer(team)
    assert _missing(load_document(team[1]), wrote) == []


def test_from_a_chat(team, as_analyst, tmp_path, capsys):
    """The same trip through a session, which is what an agent holds."""
    with as_analyst() as layer:
        s = Session()
        s.load(layer)
        r = s.propose("note", "ord_hdr", "Finance closes the books on the 5th.", by="alice")
        assert r["cell"] == "applied"
        assert _table(s.doc, "ord_hdr")["_private"]["usage_notes"] == [
            "Finance closes the books on the 5th."]
        r = s.propose("filter", "ord_hdr", {"expr": "sts_cd <> 'P'", "enforcement": "required"},
                      reason="Pending orders are not revenue.", by="alice", signal="agent")
        assert r["cell"] == "proposal"
        told = s.annotate_docs([str(CONTEXT / "messy_mart_dictionary.csv")], by="alice")
        assert told["written"] and told["used_llm"] is False
        # the claim is reported, and the filter is on nobody's view, the analyst's included
        status = s.status()["overlay"]
        assert status["pending_proposals"] == 1 and status["error"] is None
        assert [p["id"] for p in s.pending_proposals("ord_hdr")] == r["proposals"]
        filters = (_table(s.doc, "ord_hdr").get("knowledge") or {}).get("required_filters") or []
        assert "sts_cd <> 'P'" not in [f["expr"] for f in filters]
        sent = _send(tmp_path)

        # another chat, another day: the file is found by the layer's name
        again = Session()
        again.load(layer)
        assert again.status()["overlay"]["rows"] == status["rows"] > 1

    wrote = load_document(sent)
    report = _promote(team[1], sent, capsys)
    assert [p["id"] for p in report["proposals_added"]] == r["proposals"]
    assert _missing(load_document(team[1]), wrote) == []

    # the owner rules on it, and the analyst's next session says so
    assert main(["review", str(team[1]), "--answer", f"{r['proposals'][0]}=accept",
                 "--by", "raffi"]) == 0
    with as_analyst() as layer:
        s = Session()
        s.load(layer)
        status = s.overlay_status()
        assert status["pending_proposals"] == 0
        assert [(d["id"], d["status"], d["decided_by"]) for d in status["decided"]] == [
            (r["proposals"][0], "accepted", "raffi")]
        filters = _table(s.doc, "ord_hdr")["knowledge"]["required_filters"]
        assert "sts_cd <> 'P'" in [f["expr"] for f in filters]
