"""Handing notes to the shared layer from a conversation, through the MCP tool."""
from __future__ import annotations

import json

import anyio
import pytest
import yaml

from semlayer import mcp_server, overlay, telemetry
from semlayer.session import Session, save_document
from semlayer.validate import validate_document


def _shop(name="shop"):
    return {"semantic_layer": {
        "spec_version": "0.7.0", "name": name, "warehouse": "duckdb:shop.duckdb",
        "tables": [{"name": "orders", "source": "main.orders", "columns": [
            {"name": "id", "sql_type": "INTEGER"}, {"name": "sts", "sql_type": "VARCHAR"}]}]}}


@pytest.fixture(autouse=True)
def _alone(nowhere, monkeypatch):
    monkeypatch.delenv("SEMLAYER_USER", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(telemetry, "_pending", {})


@pytest.fixture
def layer(tmp_path):
    save_document(tmp_path / "layer.yaml", _shop())
    return tmp_path / "layer.yaml"


def serve(path, person="ana"):
    s = Session()
    s.person = person
    s.load(path)
    return s, mcp_server.build_server(s)


def call(srv, tool, **arguments):
    content, _ = anyio.run(srv.call_tool, tool, arguments)
    return json.loads(content[0].text)


def say(srv):
    """One note, and one rule that waits for a person."""
    call(srv, "propose_knowledge", kind="note", target="orders",
         value={"text": "Closes on the 5th."})
    call(srv, "propose_knowledge", kind="filter", target="orders",
         value={"expr": "sts <> 'X'", "enforcement": "required"}, reason="cancelled")


def body(path):
    return yaml.safe_load(path.read_text())["semantic_layer"]


def test_dry_run_reports_and_writes_nothing(layer):
    before = layer.read_bytes()
    s, srv = serve(layer)
    say(srv)
    out = call(srv, "promote_knowledge", dry_run=True)
    assert out["changed"] and out["dry_run"] and out["written_to"] is None
    assert [w["field"] for w in out["written"]] == ["usage_notes"]
    assert len(out["proposals_added"]) == 1
    assert {c["where"].split("/")[0] for c in out["changes"]} >= {"orders", "proposals"}
    assert "without `dry_run`" in out["next"]
    assert layer.read_bytes() == before
    assert [p["held_in"] for p in s.pending_proposals()] == ["annotations"]


def test_promoting_moves_the_notes_into_the_shared_layer(layer):
    s, srv = serve(layer)
    say(srv)
    notes = overlay.default_path("shop").read_bytes()
    out = call(srv, "promote_knowledge")
    assert out["written_to"] == str(layer) and "NOT applied" in out["next"]
    assert validate_document(yaml.safe_load(layer.read_text())).ok
    (t,) = body(layer)["tables"]
    assert t["knowledge"]["usage_notes"] == ["Closes on the 5th."]
    assert {(p["signal"], p["by"]) for p in t["provenance"]} == {("human", "ana")}
    assert [p["status"] for p in body(layer)["proposals"]] == ["pending"]
    assert overlay.default_path("shop").read_bytes() == notes

    # the session answers from what is now on disk
    assert [p["held_in"] for p in s.pending_proposals()] == ["layer"]
    status = call(srv, "status")
    assert status["overlay"]["pending_proposals"] == 1
    context = call(srv, "context_for_question", question="orders id")["context"]
    assert "Closes on the 5th." in context and "[private]" not in context
    assert telemetry._pending["cells"]["proposal"] == 2     # said once, promoted once

    done = layer.read_bytes()
    again = call(srv, "promote_knowledge")
    assert not again["changed"] and again["changes"] == [] and "already has" in again["next"]
    assert layer.read_bytes() == done


def test_what_a_colleague_saved_meanwhile_is_kept(layer):
    s, srv = serve(layer)
    say(srv)
    doc = _shop()
    doc["semantic_layer"]["tables"][0]["description"] = "One row per order."
    save_document(layer, doc)
    call(srv, "promote_knowledge")
    assert body(layer)["tables"][0]["description"] == "One row per order."
    assert s.base_doc["semantic_layer"]["tables"][0]["description"] == "One row per order."


def test_into_another_copy_of_the_layer(layer, tmp_path):
    before = layer.read_bytes()
    shared = tmp_path / "repo" / "layer.yaml"
    save_document(shared, _shop())
    s, srv = serve(layer)
    say(srv)
    out = call(srv, "promote_knowledge", layer_path=str(shared))
    assert out["written_to"] == str(shared) and s.layer_path == shared
    assert layer.read_bytes() == before and body(shared)["proposals"]


def test_an_agents_notes_stay_signed_by_the_agent(layer):
    _, srv = serve(layer, person=None)
    say(srv)
    call(srv, "promote_knowledge")
    (t,) = body(layer)["tables"]
    assert {p["signal"] for p in t["provenance"]} == {"agent"}


def test_notes_with_no_author_are_signed_by_whoever_promotes_them(layer):
    notes = overlay.new(_shop())
    notes["semantic_annotations"]["tables"] = [{"ref": "orders", "usage_notes": ["x"]}]
    overlay.save(overlay.default_path("shop"), notes)
    s, _ = serve(layer, person=None)
    s.promote(by="cursor/opus", signal="agent")
    (p,) = body(layer)["tables"][0]["provenance"]
    assert (p["signal"], p["by"]) == ("agent", "cursor/opus")


def test_refusals_write_nothing_and_say_what_to_do(layer, tmp_path):
    before = layer.read_bytes()
    s, srv = serve(layer)
    out = call(srv, "promote_knowledge")
    assert "no annotations" in out["error"] and "propose_knowledge" in out["next"]
    say(srv)
    save_document(tmp_path / "other.yaml", _shop("other"))
    out = call(srv, "promote_knowledge", layer_path=str(tmp_path / "other.yaml"))
    assert "'other'" in out["error"] and not out["changed"]
    out = call(srv, "promote_knowledge", layer_path=str(tmp_path / "nowhere.yaml"))
    assert out["error"] and s.layer_path == layer
    s.layer_path = None
    out = call(srv, "promote_knowledge")
    assert "`layer_path`" in out["next"]
    assert layer.read_bytes() == before


def test_a_hub_is_refused(layer, tmp_path):
    hub = tmp_path / "hub.yaml"
    save_document(hub, {"semantic_layer": {
        "spec_version": "0.7.0", "name": "hub", "warehouse": "duckdb:shop.duckdb",
        "members": [{"name": "shop", "path": "layer.yaml"}], "tables": []}})
    held = hub.read_bytes(), layer.read_bytes()
    _, srv = serve(hub)
    out = call(srv, "promote_knowledge")
    assert "is a hub" in out["error"] and "member" in out["next"]
    assert (hub.read_bytes(), layer.read_bytes()) == held


def test_with_no_layer_it_answers_with_status():
    out = call(mcp_server.build_server(Session()), "promote_knowledge")
    assert out["state"] == "no_layer"


def test_a_client_is_told_it_writes(layer):
    _, srv = serve(layer)
    (tool,) = [t for t in anyio.run(srv.list_tools) if t.name == "promote_knowledge"]
    assert tool.annotations.destructiveHint and not tool.annotations.readOnlyHint
