"""Recording what a person knows, through the MCP tools an agent calls.

Two things have to hold whatever is said: the shared layer's file does not
change, and a claim that would change a number is never applied. The rest is
about the words the agent gets back, since they are all it has to tell the
user what happened.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import anyio
import pytest
import yaml

from semlayer import mcp_server, overlay, telemetry, telemetry_schema
from semlayer.cq.answer import semantic_context
from semlayer.knowledge import KINDS
from semlayer.session import Session, save_document
from semlayer.validate import validate_annotations

FILTER = {"expr": "sts <> 'X'", "enforcement": "required"}


def _shop():
    """Orders joined to shops, a daily table, a metric, a route."""
    def col(name, sql_type, **more):
        return {"name": name, "sql_type": sql_type, **more}

    return copy.deepcopy({"semantic_layer": {
        "spec_version": "0.7.0", "name": "shop", "warehouse": "duckdb:shop.duckdb",
        "tables": [
            {"name": "orders", "source": "main.orders", "description": "One row per order.",
             "ai_context": "Loaded nightly.", "knowledge": {"usage_notes": ["Times are UTC."]},
             "columns": [col("id", "INTEGER"), col("sts", "VARCHAR"),
                         col("amt", "DECIMAL", semantic_type="monetary_value",
                             entity_role="measure"),
                         col("shop_id", "INTEGER")]},
            {"name": "shops", "source": "main.shops",
             "columns": [col("id", "INTEGER"), col("region", "VARCHAR")]},
            {"name": "daily", "source": "main.daily",
             "columns": [col("day", "DATE"), col("amt", "DECIMAL")]}],
        "relationships": [{"name": "orders_shops", "cardinality": "many_to_one",
                           "from": {"table": "orders", "columns": ["shop_id"]},
                           "to": {"table": "shops", "columns": ["id"]}}],
        "metrics": [{"name": "revenue", "type": "simple", "measure": "orders.amt",
                     "agg": "sum", "synonyms": ["sales", "turnover", "income"]}],
        "repo_knowledge": {"routing": [{"intent": "daily amounts", "use": ["daily"]}]}}})


@pytest.fixture(autouse=True)
def _alone(nowhere, monkeypatch):
    monkeypatch.delenv("SEMLAYER_USER", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(telemetry, "_pending", {})
    return nowhere


@pytest.fixture
def layer(tmp_path):
    save_document(tmp_path / "layer.yaml", _shop())
    return tmp_path / "layer.yaml"


def serve(path, person=None):
    s = Session()
    s.person = person
    s.load(path)
    return s, mcp_server.build_server(s)


def call(srv, tool, **arguments):
    content, _ = anyio.run(srv.call_tool, tool, arguments)
    return json.loads(content[0].text)


def written() -> dict:
    return yaml.safe_load(overlay.default_path("shop").read_text())["semantic_annotations"]


# ---------- one statement ----------


def test_a_note_is_in_effect_in_the_same_session(layer):
    before = layer.read_bytes()
    s, srv = serve(layer, "ana")
    out = call(srv, "propose_knowledge", kind="note", target="orders",
               value={"text": "Finance closes on the 5th."})
    assert (out["cell"], out["where"]) == ("applied", "orders")
    assert out["document"] == str(overlay.default_path("shop"))
    assert "private" in out["next"] and "Do not ask" in out["next"]
    context = call(srv, "context_for_question", question="orders amt")["context"]
    assert "  rule: Times are UTC.\n  rule: [private] Finance closes on the 5th." in context
    assert layer.read_bytes() == before
    assert validate_annotations(overlay.load(out["document"]), s.base_doc).ok


def test_a_rule_that_changes_a_number_is_recorded_and_not_applied(layer):
    before = layer.read_bytes()
    _, srv = serve(layer, "ana")
    out = call(srv, "propose_knowledge", kind="filter", target="orders", value=FILTER,
               reason="cancelled orders are not revenue", evidence="handbook p. 4")
    assert out["cell"] == "proposal" and "NOT applied" in out["next"]
    (p,) = written()["proposals"]
    assert out["proposals"] == [p["id"]]
    assert (p["by"], p["signal"], p["evidence"]) == ("ana", "human", ["handbook p. 4"])

    detail = call(srv, "table_detail", name="orders")
    assert [x["id"] for x in detail["pending_proposals"]] == [p["id"]]
    assert "required_filters" not in detail
    assert call(srv, "check_sql", sql="select sum(amt) from orders")["errors"] == 0

    answer = call(srv, "context_for_question", question="orders amt")
    q = answer["open_questions"][0]
    assert {k: q[k] for k in ("kind", "key", "decided_by", "gates_behaviour", "held_in")} == {
        "kind": "proposal", "key": p["id"], "decided_by": "nobody", "gates_behaviour": True,
        "held_in": "annotations"}
    assert "sts <> 'X'" in q["claim"] and "NOT applied" in answer["next"]
    assert "required_filter" not in answer["context"]

    again = call(srv, "propose_knowledge", kind="filter", target="orders", value=FILTER)
    assert not again["written"] and "on record" in again["next"]
    assert layer.read_bytes() == before


def test_a_proposal_reaches_an_answer_only_over_its_own_tables(layer):
    from semlayer.agent_query import assumptions, with_proposals

    s, srv = serve(layer, "ana")
    call(srv, "propose_knowledge", kind="metric", target="metrics/per_shop", value={
        "type": "ratio", "numerator": "orders.amt", "denominator": "shops.id"})
    doc = with_proposals(s.doc, s.pending_proposals())
    for table, n in (("orders", 1), ("shops", 1), ("daily", 0)):
        found = [a for a in assumptions(doc, [table]) if a["kind"] == "proposal"]
        assert len(found) == n, table


@pytest.mark.parametrize("value", [
    '{"text": "Closes on the 5th."}', {"text": "Closes on the 5th."}, "Closes on the 5th."])
def test_a_value_may_be_json_text_an_object_or_the_one_field(layer, value):
    _, srv = serve(layer, "ana")
    assert call(srv, "propose_knowledge", kind="note", target="orders",
                value=value)["cell"] == "applied"
    assert written()["tables"][0]["usage_notes"] == ["Closes on the 5th."]


def test_a_note_that_only_looks_like_json_stays_a_note(layer):
    _, srv = serve(layer, "ana")
    call(srv, "propose_knowledge", kind="note", target="orders", value="[old] ask Dana")
    assert written()["tables"][0]["usage_notes"] == ["[old] ask Dana"]


@pytest.mark.parametrize(("kind", "target", "value"), [
    ("filter", "orders", {"expr": "nope = 1"}), ("note", "nowhere", "x"),
    ("dance", "orders", "x"), ("filter", "orders", "{bad json"), ("note", "", "x"),
    ("note", "orders", "")])
def test_a_refusal_says_why_and_writes_nothing(layer, kind, target, value):
    _, srv = serve(layer, "ana")
    out = call(srv, "propose_knowledge", kind=kind, target=target, value=value)
    assert out["cell"] == "refused" and out["reason"] and "Nothing was recorded" in out["next"]
    assert not overlay.default_path("shop").exists()


def test_every_kind_is_described_to_the_agent(layer):
    _, srv = serve(layer)
    tool = next(t for t in anyio.run(srv.list_tools) if t.name == "propose_knowledge")
    props = tool.inputSchema["properties"]
    for kind in KINDS:
        assert kind in props["kind"]["description"], kind
        assert f"\n{kind}: " in f"\n{props['value']['description']}", kind
    assert tool.annotations.readOnlyHint is False and tool.annotations.destructiveHint is False
    assert "recorded as a\n        proposal and not applied" in tool.description


# ---------- who said it ----------


def test_without_a_name_the_agent_signs(layer, monkeypatch):
    monkeypatch.setattr(mcp_server, "_client_name", lambda srv: "claude-code")
    s, srv = serve(layer)
    s.person = "from git"           # learned later, and not proof of who is talking
    call(srv, "propose_knowledge", kind="filter", target="orders", value=FILTER, model="opus")
    p = written()["proposals"][0]
    assert (p["by"], p["signal"]) == ("claude-code/opus", "agent")
    assert written()["author"] == {"by": "claude-code/opus", "signal": "agent"}


def test_outside_a_request_the_client_has_no_name(layer):
    _, srv = serve(layer)
    call(srv, "propose_knowledge", kind="filter", target="orders", value=FILTER)
    assert written()["proposals"][0]["by"] == "mcp-client"


def test_the_environment_can_name_the_person(layer, monkeypatch):
    monkeypatch.setenv("SEMLAYER_USER", "ana")
    s, srv = serve(layer)
    call(srv, "propose_knowledge", kind="filter", target="orders", value=FILTER)
    assert (written()["proposals"][0]["by"], s.person) == ("ana", "ana")


def test_the_command_line_can_name_the_person(layer, monkeypatch):
    from semlayer.cli import main

    seen = []

    class Srv:
        def run(self):
            pass

    monkeypatch.setattr(mcp_server, "build_server", lambda s: seen.append(s.person) or Srv())
    assert main(["mcp", str(layer), "--by", "ana"]) == 0 and seen == ["ana"]


# ---------- documents ----------


class Stub:
    model = "stub"

    def __init__(self):
        self.calls = 0

    def complete(self, system, user, max_tokens=1500):
        self.calls += 1
        return json.dumps({"usage_notes": ["Closes on the 5th."], "statements": [
            {"kind": "filter", "text": "Never count cancelled orders.", "expr": "sts <> 'X'"},
            {"kind": "other", "text": "Ask Dana."}]})


@pytest.fixture
def docs(tmp_path):
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "handbook.md").write_text("# orders\nFinance closes on the 5th.\n")
    (folder / "lunch.md").write_text("# Menu\nSoup.\n")
    (folder / "dd.csv").write_text("table,column,description\nshops,region,Sales region\n")
    return folder


def test_a_model_reads_nothing_until_the_user_agrees(layer, docs, monkeypatch):
    s, srv = serve(layer)
    stub = Stub()
    monkeypatch.setattr(s, "_api_key", lambda: "k")
    monkeypatch.setattr(s, "_provider", lambda: stub)
    out = call(srv, "annotate_from_docs", paths=str(docs))
    assert out["confirm_required"] is True and out["model_calls"] == 1
    assert out["would_send"] == [str(docs / "handbook.md")]     # the rest is not sent
    assert "confirmed" in out["next"] and "no_llm" in out["next"]
    assert stub.calls == 0 and not overlay.default_path("shop").exists()

    out = call(srv, "annotate_from_docs", paths=str(docs), confirmed=True)
    assert out["used_llm"] and stub.calls == 1
    assert out["cells"] == {"applied": 2, "reviewed": 0, "proposal": 1, "refused": 1}
    assert out["kinds"] == {"describe": 1, "note": 1, "filter": 1, "other": 1}
    assert "NOT applied" in out["next"]
    p = written()["proposals"][0]
    assert (p["by"], p["signal"]) == ("mcp-client", "agent")


@pytest.mark.parametrize("args", [{"no_llm": True}, {}])
def test_with_nothing_to_send_there_is_nothing_to_ask(layer, docs, args):
    """Either the caller said so, or there is no key."""
    _, srv = serve(layer, "ana")
    out = call(srv, "annotate_from_docs", paths=f"{docs / 'dd.csv'}, {docs / 'handbook.md'}",
               **args)
    assert out["used_llm"] is False and out["descriptions"] == ["shops.region"]
    assert "No model read the prose" in out["next"]


@pytest.mark.parametrize("paths", ["", "/no/such/file.md"])
@pytest.mark.parametrize("key", [None, "k"])
def test_documents_that_are_not_there(layer, monkeypatch, paths, key):
    s, srv = serve(layer)
    monkeypatch.setattr(s, "_api_key", lambda: key)
    out = call(srv, "annotate_from_docs", paths=paths)
    assert out["error"] and out["next"] and not overlay.default_path("shop").exists()


def test_infer_reads_documents(built_fixture, docs):
    s = Session(f"duckdb:{built_fixture('fan_trap')}")
    srv = mcp_server.build_server(s)
    bad = call(srv, "infer", use_llm=False, context="/no/such/file.md")
    assert "matched nothing" in bad["error"] and s.job is None
    (docs / "dd.csv").write_text("table,column,description\norders,order_id,The order number\n")
    out = call(srv, "infer", use_llm=False, wait_seconds=60, context=str(docs / "dd.csv"))
    assert out["state"] == "ready", out.get("error")
    detail = call(srv, "table_detail", name="orders")
    assert "The order number" in [c.get("description") for c in detail["columns"]]


# ---------- what the reading tools show ----------


def test_without_annotations_nothing_new_is_in_the_payloads(layer):
    _, srv = serve(layer)
    assert call(srv, "status")["overlay"] is None
    detail = call(srv, "table_detail", name="orders")
    assert detail["usage_notes"] == ["Times are UTC."]
    assert not {"private", "hidden", "pending_proposals"} & set(detail)
    answer = call(srv, "context_for_question", question="orders amt")
    assert "private" not in json.dumps(answer) and "NOT applied" not in answer["next"]


def test_status_counts_what_is_private_and_pending(layer):
    _, srv = serve(layer, "ana")
    call(srv, "propose_knowledge", kind="note", target="orders", value="x")
    call(srv, "propose_knowledge", kind="filter", target="orders", value=FILTER)
    out = call(srv, "status")
    assert out["overlay"]["path"] == str(overlay.default_path("shop"))
    assert (out["overlay"]["rows"], out["overlay"]["pending_proposals"]) == (1, 1)
    assert out["layer"]["pending_proposals"] == 1


def test_status_over_a_set_says_member_proposals_are_not_counted(layer, tmp_path):
    member = _shop()
    member["semantic_layer"]["name"] = "m"
    save_document(tmp_path / "m.yaml", member)
    save_document(tmp_path / "hub.yaml", {"semantic_layer": {
        "spec_version": "0.7.0", "name": "hub", "tables": [],
        "members": [{"name": "m", "path": "m.yaml"}]}})
    _, srv = serve(tmp_path / "hub.yaml")
    assert call(srv, "status")["layer"]["members_not_included"] is True
    _, srv = serve(layer)
    assert "members_not_included" not in call(srv, "status")["layer"]


def test_private_content_is_marked_wherever_it_is_read(layer):
    _, srv = serve(layer, "ana")
    for kind, target, value in [
            ("note", "orders", "Closes on the 5th."), ("describe", "shops", "Our shops."),
            ("describe", "orders.sts", "Order state."), ("synonym", "orders", ["bookings"]),
            ("synonym", "metrics/revenue", ["topline"]),
            ("filter", "orders", {"expr": "amt > 0"}),
            ("route", "refund checks", {"use": ["orders"]})]:
        assert call(srv, "propose_knowledge", kind=kind, target=target,
                    value=value)["cell"] == "applied", kind
    d = call(srv, "table_detail", name="orders")
    assert d["usage_notes"] == [{"text": "Times are UTC.", "private": False},
                                {"text": "Closes on the 5th.", "private": True}]
    assert [f["private"] for f in d["required_filters"]] == [True]
    assert d["private"] == {"synonyms": ["bookings"]}
    sts = next(c for c in d["columns"] if c["name"] == "sts")
    assert sts["private"] == {"description": "Order state."}
    shops = next(t for t in call(srv, "get_tables") if t["name"] == "shops")
    assert shops["description_private"] is True
    assert call(srv, "route_intent", intent="refund checks")[0]["private"] is True
    assert call(srv, "get_metrics")[0]["private"] == {"synonyms": ["topline"]}
    assert call(srv, "semantic_search", query="bookings")[0]["name"] == "orders"
    text = call(srv, "context_for_question", question="bookings topline refund checks")["context"]
    for line in ("aka: [private] bookings", "required_filter [private] [advisory; all queries]",
                 "— [private] Our shops.", "sts VARCHAR — [private] Order state.",
                 "[aka sales, turnover, [private] topline]", "ROUTING [private] 'refund checks'"):
        assert line in text, line
    assert "_private" not in text + json.dumps(d)


def test_private_context_is_told_apart_from_the_layers(layer):
    s, srv = serve(layer, "ana")
    call(srv, "propose_knowledge", kind="describe", target="shops", value="Our shops.")
    base = s.base_doc
    base["semantic_layer"]["tables"][1]["description"] = "One row per shop."
    base["semantic_layer"]["tables"][1]["ai_context"] = "From the CRM."
    s.doc = base
    text = semantic_context(s.doc, "shops region")
    assert "— One row per shop." in text
    assert "  note: From the CRM.\n  note: [private] Our shops." in text


def test_a_hidden_table_is_not_offered_and_still_answers(layer):
    _, srv = serve(layer, "ana")
    assert call(srv, "propose_knowledge", kind="hide", target="shops")["cell"] == "applied"
    assert {t["name"] for t in call(srv, "get_tables")} == {"orders", "daily"}
    assert call(srv, "get_domains")[0]["tables"] == 2
    content, _ = anyio.run(srv.call_tool, "semantic_search", {"query": "shops region"})
    assert "shops" not in content[0].text
    answer = call(srv, "context_for_question", question="orders amt by region")
    assert "shops" not in answer["tables"]
    assert "shops (" not in answer["context"].split("OTHER TABLES:")[1]
    assert call(srv, "table_detail", name="shops")["hidden"] is True


def test_the_layers_own_proposals_are_review_questions(tmp_path):
    from semlayer.knowledge import Target, filter_rule

    doc = _shop()
    r = filter_rule(Target.layer(doc, suggest=True), "orders", FILTER["expr"], "cancelled",
                    required=True, by="bo")
    save_document(tmp_path / "layer.yaml", doc)
    _, srv = serve(tmp_path / "layer.yaml", "ana")
    # her own is in her file, where a verdict on the layer cannot reach it
    call(srv, "propose_knowledge", kind="deprecate", target="daily", value="orders")
    asked = [q for q in call(srv, "review_questions")["questions"] if q["kind"] == "proposal"]
    assert [q["key"] for q in asked] == r["proposals"]
    assert asked[0]["gates_behaviour"] and "bo proposed it" in asked[0]["engine_saw"]
    held = {p["held_in"] for p in call(srv, "context_for_question",
                                       question="orders daily amt")["open_questions"]
            if p["kind"] == "proposal"}
    assert held == {"layer", "annotations"}


# ---------- the offer after every answer ----------


def test_the_agent_is_no_longer_told_to_offer(layer):
    s, srv = serve(layer)
    record = "If the user states a fact about the data, record it with propose_knowledge."
    for reason in (None, "warehouse_unreachable"):
        if reason:
            s.note_cannot_execute(reason, "no driver")
        text = call(srv, "context_for_question", question="orders")["next"]
        assert record in text and "offer" not in text
    for name in ("agent_query.py", "mcp_server.py"):
        source = Path(mcp_server.__file__).with_name(name).read_text()
        assert "to record a correction" not in " ".join(source.replace('"', "").split())


def test_run_sql_carries_the_proposal_under_the_answer(layer, tmp_path):
    import duckdb

    db = tmp_path / "shop.duckdb"
    con = duckdb.connect(str(db))
    con.execute("create table orders as select 1 id, 'X' sts, 5.0 amt, 1 shop_id")
    con.close()
    s, srv = serve(layer, "ana")
    s.select(f"duckdb:{db}")
    s.load(layer)
    call(srv, "propose_knowledge", kind="filter", target="orders", value=FILTER)
    out = call(srv, "run_sql", sql="select sum(amt) as total from orders")
    assert out["ran"] and out["rows"] == [[5.0]]
    assert out["assumptions"][0]["kind"] == "proposal"
    assert "NOT applied" in out["next"] and "offer" not in out["next"]


# ---------- telemetry ----------


def test_only_counts_of_our_own_words_are_noted(layer):
    _, srv = serve(layer, "ana")
    call(srv, "propose_knowledge", kind="note", target="orders", value="Payroll is secret.")
    call(srv, "propose_knowledge", kind="filter", target="orders", value=FILTER)
    call(srv, "propose_knowledge", kind="filter", target="orders", value=FILTER)    # on record
    call(srv, "propose_knowledge", kind="payroll", target="orders", value="x")
    assert telemetry_schema.serialize(telemetry._pending) == {
        "tools": telemetry_schema._tools(mcp_server._TOOLS_SEEN),
        "cells": {"applied": 1, "reviewed": 0, "proposal": 1, "refused": 1},
        "kinds": {"note": 1, "filter": 1, "other": 1}}


def test_the_telemetry_vocabulary_is_ours():
    assert set(KINDS) == set(telemetry_schema.STATEMENT_KINDS) - {"other"}
    assert telemetry_schema.SCHEMA >= 6 and "promote" in telemetry_schema.EVENTS
    names = ["annotate_from_docs", "propose_knowledge"]
    assert telemetry_schema.serialize({"tools": names}) == {"tools": names}
    assert telemetry_schema.serialize({"cells": "orders", "kinds": ["orders"]}) == {}
    assert telemetry_schema.serialize({"cells": {"orders": 3, "applied": "x"}}) == {
        "cells": {"applied": 0, "reviewed": 0, "proposal": 0, "refused": 0}}
    assert telemetry_schema.serialize({"kinds": {"note": 5000, "orders": 2, "fk": 0}}) == {
        "kinds": {"note": 999, "other": 2}}


@pytest.mark.parametrize(("argv", "cells", "kinds"), [
    (["annotate", "LAYER", "note", "orders", "x"], {"applied": 1}, {"note": 1}),
    (["annotate", "LAYER", "note", "nowhere", "x"], {"refused": 1}, {"note": 1}),
    (["annotate", "LAYER", "filter", "orders", "--expr", "amt > 0", "--reason", "r",
      "--required", "--private"], {"proposal": 1}, {"filter": 1})])
def test_the_command_line_counts_the_same_way(layer, argv, cells, kinds):
    from semlayer.cli import main

    main([str(layer) if a == "LAYER" else a for a in argv])
    out = telemetry_schema.serialize(telemetry._pending)
    assert {k: n for k, n in out["cells"].items() if n} == cells and out["kinds"] == kinds


def test_promote_counts_what_it_wrote_and_a_dry_run_nothing(layer):
    from semlayer.cli import main

    _, srv = serve(layer, "ana")
    call(srv, "propose_knowledge", kind="note", target="orders", value="x")
    call(srv, "propose_knowledge", kind="filter", target="orders", value=FILTER)
    telemetry._pending.clear()
    assert main(["promote", str(layer), "--dry-run"]) == 0
    assert not any(telemetry._pending["cells"].values())
    assert main(["promote", str(layer)]) == 0
    assert telemetry_schema.serialize(telemetry._pending)["cells"] == {
        "applied": 1, "reviewed": 0, "proposal": 1, "refused": 0}


def test_an_inference_from_the_chat_does_not_repeat_the_sessions_counts(layer, monkeypatch):
    from semlayer.session import InferJob

    rows = []
    monkeypatch.setattr(telemetry, "record", lambda event, t=None, **p: rows.append(
        telemetry_schema.serialize({**telemetry._pending, **p})))
    s, srv = serve(layer, "ana")
    call(srv, "propose_knowledge", kind="note", target="orders", value="x")
    s._note_infer(InferJob("duckdb:x", None, None), 0.0)
    assert rows and not {"cells", "kinds"} & set(rows[0])


@pytest.mark.parametrize(("tool", "arguments"), [
    ("propose_knowledge", {"kind": "note", "target": "orders", "value": "x"}),
    ("annotate_from_docs", {"paths": "x.md"})])
def test_with_no_layer_the_tools_answer_with_status(tool, arguments):
    out = call(mcp_server.build_server(Session()), tool, **arguments)
    assert out["state"] == "no_layer" and out["next"]
