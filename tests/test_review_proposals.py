"""Proposals in the review queue: the one kind of question the engine did not raise."""

import copy
import json

import pytest

from semlayer import agent_review, overlay, review
from semlayer import knowledge as k
from semlayer.cli import main
from semlayer.errors import SpecError
from semlayer.session import Session, save_document
from semlayer.validate import load_document, validate_document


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


@pytest.fixture(autouse=True)
def _no_author():
    yield
    review.set_author(None)


def _propose(doc, kind, target, value, reason="because"):
    r = k.state(k.Target.layer(doc, suggest=True), kind, target, value, reason, "alice")
    assert r["cell"] == "proposal", r
    return r["proposals"][0]


def _question(doc, pid):
    asked, _ = review.group(review.collect(doc), doc)
    return next(q for q in asked if q.key == pid)


def _held(doc, pid):
    return next(p for p in doc["semantic_layer"]["proposals"] if p["id"] == pid)


def _route(doc):
    return doc["semantic_layer"]["repo_knowledge"]["routing"][0]


METRIC = {"type": "ratio", "numerator": "orders.amt", "denominator": "orders.id"}

# statement, the object it lands on, a check of the object, the field in provenance
ACCEPTED = [
    (("filter", "orders", {"expr": "sts <> 'X'", "enforcement": "required", "scope": "measures"}),
     _table, lambda t: t["knowledge"]["required_filters"] == [
         {"expr": "sts <> 'X'", "enforcement": "required", "reason": "because",
          "scope": "measures"}], "required_filters"),
    (("deprecate", "daily", "orders"), lambda d: _table(d, "daily"),
     lambda t: t["deprecation"] == {"replacement": "orders", "reason": "because"}, "deprecation"),
    (("fk", "orders.shop_id", {"references": "shops.id", "relationship": "one_to_one"}),
     lambda d: _col(d, "shop_id"),
     lambda c: c["foreign_key"] == {"references": "shops.id", "relationship": "one_to_one"},
     "foreign_key"),
    (("type", "orders.sts", "enum/dimension"), lambda d: _col(d, "sts"),
     lambda c: c["semantic_type"] == "enum", "semantic_type"),
    (("type", "orders", "fact"), _table, lambda t: t["table_type"] == "fact", "table_type"),
    (("metric", "aov", METRIC), lambda d: d["semantic_layer"]["metrics"][-1],
     lambda m: m["name"] == "aov" and m["denominator"] == "orders.id", None),
    (("describe", "orders", "Better."), _table, lambda t: t["description"] == "Better.",
     "description"),
    (("route", "daily sales", {"avoid": [{"table": "shops", "reason": "no"}]}), _route,
     lambda r: r["use"] == ["daily"] and [a["table"] for a in r["avoid"]] == ["orders", "shops"],
     None),
    (("decode", "orders.sts", {"value": "C", "meaning": "Completed"}), lambda d: _col(d, "sts"),
     lambda c: c["enum_values"] == [
         {"value": "C", "meaning": "Completed", "decode_source": "human"}], "enum_values"),
]


@pytest.mark.parametrize("said,find,holds,field", ACCEPTED, ids=[a[0][0] for a in ACCEPTED])
def test_accept_writes_the_value(said, find, holds, field):
    doc = _shop()
    pid = _propose(doc, *said)
    _valid(doc)
    q = _question(doc, pid)
    assert q.kind == "proposal" and q.items[0].ref == f"proposals.{pid}" and len(q.items) == 1
    assert review.check_proposal(doc, q, "accept") is None
    review.set_author("bob")
    assert review.answer(doc, q, "accept") == 1
    _valid(doc)
    obj = find(doc)
    assert holds(obj), obj
    assert obj["lifecycle"] == ("deprecated" if said[0] == "deprecate" else "reviewed")
    last = obj["provenance"][-1]
    assert (last["signal"], last["by"], last.get("field")) == ("human", "bob", field)
    assert last["detail"].startswith(f"proposal {pid} by alice")
    p = _held(doc, pid)
    assert (p["status"], p["decided_by"]) == ("accepted", "bob") and isinstance(p["decided"], str)
    assert not [i for i in review.collect(doc) if i.kind == "proposal"]
    (d,) = [d for d in review.decisions(doc) if d.proposed_by]
    assert (d.verdict, d.by, d.proposed_by) == ("accepted", "bob", "alice")
    assert pid in d.what and d.where == p["target"]
    assert all("proposal p-" not in x.what or x.proposed_by for x in review.decisions(doc))


def test_reject_changes_nothing_else():
    doc = _shop()
    pid = _propose(doc, "deprecate", "daily", "orders")
    review.set_author("bob")
    review.answer(doc, _question(doc, pid), "reject")
    p = doc["semantic_layer"].pop("proposals")[0]
    assert (p["status"], p["decided_by"]) == ("rejected", "bob")
    assert doc == _shop()


def test_a_claim_is_checked_again_when_it_is_accepted():
    doc = _shop()
    pid = _propose(doc, "deprecate", "daily", "orders")
    _table(doc)["lifecycle"] = "deprecated"
    before, q = copy.deepcopy(doc), _question(doc, pid)
    assert "itself deprecated" in review.check_proposal(doc, q, "accept")
    assert review.check_proposal(doc, q, "reject") is None
    with pytest.raises(SpecError, match="itself deprecated"):
        review.answer(doc, q, "accept")
    assert doc == before


def test_what_would_break_the_layer_cannot_be_accepted():
    doc = _shop()
    pid = _propose(doc, "type", "orders.amt", "code/dimension")
    assert "no longer validate" in review.check_proposal(doc, _question(doc, pid), "accept")


def test_agents_do_not_decide_proposals():
    doc = _shop()
    pid = _propose(doc, "describe", "orders", "Better.")
    q = _question(doc, pid)
    assert "proposal" in review.GATING_KINDS
    review.set_author("bot", "agent")
    for verdict in ("accept", "reject"):
        assert "person" in review.check_proposal(doc, q, verdict, "agent")
        with pytest.raises(SpecError, match="person"):
            review.answer(doc, q, verdict)
    r = agent_review.answer(doc, pid, "accept", "agent", by="bot", note="looks right")
    assert not r["recorded"] and r["propose_instead"] and r["note_recorded"]
    assert _held(doc, pid)["status"] == "pending"
    r = agent_review.answer(doc, pid, "set:x", "person", by="bob")
    assert "not available" in r["why"]
    r = agent_review.answer(doc, pid, "accept", "person", by="bob")
    assert r["recorded"] and _table(doc)["description"] == "Better."


def test_what_is_said_goes_on_the_table_and_under_the_decision():
    doc = _shop()
    pid = _propose(doc, "deprecate", "daily", "orders")
    q = _question(doc, pid)
    review.set_author("bob")
    assert review.say(doc, q, "ops still reads it")["tables"] == ["daily"]
    assert _question(doc, pid).notes                    # its key did not move
    review.answer(doc, _question(doc, pid), "reject")
    (d,) = [d for d in review.decisions(doc) if d.verdict == "rejected"]
    assert d.said == ["ops still reads it"] and not review.undecided_says(doc)
    _valid(doc)


def test_a_metric_over_other_metrics_names_no_table():
    doc = _shop()
    pid = _propose(doc, "metric", "double", {"type": "derived", "expr": "revenue * 2",
                                              "input_metrics": ["revenue"]})
    q = _question(doc, pid)
    assert q.items[0].table == "" and review.check_say(doc, q)
    assert q.as_dict()["distinct_names"] == ["metrics/double"]


def test_session_records_a_ruling_on_a_proposal_in_the_layer(tmp_path):
    doc = _shop()
    pid = _propose(doc, "describe", "orders", "Better.")
    save_document(tmp_path / "layer.yaml", doc)
    s = Session()
    s.load(tmp_path / "layer.yaml")
    assert s.review_answer(pid, "accept", "person", by="bob")["recorded"]
    assert _table(s.doc)["description"] == "Better."
    assert _table(load_document(tmp_path / "layer.yaml"))["description"] == "Better."


# ---------- the command ----------


@pytest.fixture
def layer(tmp_path):
    doc = _shop()
    ids = [_propose(doc, "filter", "orders", {"expr": "sts <> 'X'", "enforcement": "required"},
                    "never counts cancelled"), _propose(doc, "deprecate", "daily", "orders")]
    p = tmp_path / "layer.yaml"
    save_document(p, doc)
    return p, ids


def test_cli_lists_and_answers(layer, capsys):
    path, (keep, drop) = layer
    assert main(["review", str(path), "--list"]) == 0
    out = capsys.readouterr().out
    assert "alice proposed it on" in out and "never counts cancelled" in out
    assert "checks: parses: ok" in out and f"key: {keep}" in out
    assert main(["review", str(path), "--list", "--json"]) == 0
    listed = {q["key"]: q for q in json.loads(capsys.readouterr().out)["questions"]}
    assert listed[keep]["proposal"]["value"]["expr"] == "sts <> 'X'"
    assert main(["review", str(path), "--answer", f"{keep}=accept,{drop}=reject",
                 "--by", "bob"]) == 0
    doc = load_document(path)
    _valid(doc)
    assert _table(doc)["lifecycle"] == "reviewed" and "deprecation" not in _table(doc, "daily")
    capsys.readouterr()
    assert main(["review", str(path), "--decisions"]) == 0
    out = capsys.readouterr().out
    assert "2 decisions: 1 accepted, 1 rejected" in out and "by alice" in out and "bob" in out


@pytest.mark.parametrize("extra", [["--agent"], []])
def test_cli_one_bad_verdict_writes_none(layer, capsys, extra):
    path, (keep, drop) = layer
    before = path.read_bytes()
    second = "accept" if extra else "set:x"
    assert main(["review", str(path), "--answer", f"{keep}=accept,{drop}={second}",
                 "--by", "bot", *extra]) == 2
    assert path.read_bytes() == before


@pytest.mark.parametrize("flat", [[], ["--flat"]])
def test_cli_interactive_goes_on_past_one_that_cannot_be_accepted(layer, capsys, monkeypatch,
                                                                  flat):
    path, (keep, drop) = layer
    doc = load_document(path)
    _table(doc)["columns"][1]["name"] = "status"        # the filter's column was renamed
    save_document(path, doc)
    monkeypatch.setattr("builtins.input", lambda prompt: "a")
    assert main(["review", str(path), "--by", "bob", *flat]) == 0
    assert "not recorded: it cannot be accepted" in capsys.readouterr().out
    doc = load_document(path)
    assert (_held(doc, keep)["status"], _held(doc, drop)["status"]) == ("pending", "accepted")


def test_a_hub_shows_its_own_proposals_only(tmp_path, capsys):
    member = _shop()
    _propose(member, "describe", "orders", "Better.")
    save_document(tmp_path / "shop.yaml", member)
    pid = _propose(_shop(), "deprecate", "daily", "orders")
    from semlayer.validate import proposal_id
    value = {"replacement": "shop/orders"}
    pid = proposal_id("deprecation", "shop/daily", value)
    hub = tmp_path / "acme.yaml"
    save_document(hub, {"semantic_layer": {
        "spec_version": "0.7.0", "name": "acme", "members": [{"name": "shop", "path": "shop.yaml"}],
        "proposals": [{"id": pid, "kind": "deprecation", "target": "shop/daily", "value": value,
                       "by": "alice", "signal": "human", "date": "2026-12-24",
                       "status": "pending"}]}})
    assert main(["validate", str(hub)]) == 0
    capsys.readouterr()
    assert main(["review", str(hub), "--list", "--json"]) == 0
    assert [q["key"] for q in json.loads(capsys.readouterr().out)["questions"]] == [pid]
    assert main(["review", str(hub), "--answer", f"{pid}=accept", "--by", "bob"]) == 2
    assert "member's file" in capsys.readouterr().err
    assert main(["review", str(hub), "--answer", f"{pid}=reject", "--by", "bob"]) == 0
    assert _held(overlay_doc := load_document(hub), pid)["status"] == "rejected"
    assert "tables" not in overlay_doc["semantic_layer"]


def test_the_whole_way_round(tmp_path, capsys):
    """Said privately, handed over, accepted: then nothing is left pending for its author."""
    path = tmp_path / "layer.yaml"
    save_document(path, _shop())
    analyst = Session()
    analyst.load(path)
    pid = analyst.propose("filter", "orders", {"expr": "sts <> 'X'", "enforcement": "required"},
                          "never", by="alice")["proposals"][0]
    assert "required_filters" not in _table(analyst.doc)["knowledge"]
    assert main(["promote", str(path), "--from", str(overlay.default_path("shop"))]) == 0
    assert main(["review", str(path), "--answer", f"{pid}=accept", "--by", "bob"]) == 0
    analyst.load(path)
    assert analyst.pending_proposals() == []
    (d,) = analyst.overlay_status()["decided"]
    assert (d["id"], d["status"], d["decided_by"]) == (pid, "accepted", "bob")
    assert _table(analyst.doc)["knowledge"]["required_filters"][0]["enforcement"] == "required"
