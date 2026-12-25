# SPDX-License-Identifier: FSL-1.1-ALv2
"""Annotations documents: the closed schema is the rule about what a private file may say."""

import copy
import json
from pathlib import Path

import jsonschema
import pytest
import yaml

from semlayer.validate import (
    proposal_id,
    validate_annotations,
    validate_any,
    validate_document,
    validate_file,
)

SPEC = Path(__file__).resolve().parent.parent / "spec"
ANNOTATIONS_SCHEMA = json.loads((SPEC / "semantic-annotations.schema.json").read_text())
LAYER_SCHEMA = json.loads((SPEC / "semantic-layer.schema.json").read_text())

FILTER = {"expr": "status <> 'cancelled'", "enforcement": "required", "scope": "all"}

DOC = yaml.safe_load("""
semantic_annotations:
  spec_version: 0.7.0
  base:
    name: acme
    warehouse: duckdb:acme
  author: {by: alice, signal: human}
  tables:
    - ref: ord_hdr
      description: "One row per order."
      ai_context: "Ask finance about March."
      synonyms: [orders, order header]
      usage_notes: ["Finance closes on the 5th; prior month is final after that."]
      hidden: false
      advisory_filters:
        - {expr: "region = 'EMEA'", reason: "my territory"}
      common_queries:
        - {question: "How many orders?", sql: "SELECT COUNT(*) FROM ord_hdr"}
      columns:
        - ref: status
          description: "Order state."
          ai_context: "Free text before 2020."
          synonyms: [state]
  metrics:
    - {ref: net_revenue, synonyms: [net rev], ai_context: "After refunds."}
  routing:
    - {intent: "revenue by territory", use: [fct_orders_daily]}
  proposals: []
""")

BASE = {"semantic_layer": {
    "spec_version": "0.7.0", "name": "acme", "warehouse": "duckdb:acme",
    "tables": [
        {"name": "ord_hdr", "source": "main.ord_hdr", "columns": [
            {"name": "status", "sql_type": "VARCHAR"},
            {"name": "amount", "sql_type": "DOUBLE",
             "aggregations": {"default": "sum", "allowed": ["sum"]}}]},
        {"name": "fct_orders_daily", "source": "main.fct_orders_daily",
         "columns": [{"name": "day", "sql_type": "DATE"}]}],
    "metrics": [{"name": "net_revenue", "type": "simple", "measure": "ord_hdr.amount", "agg": "sum"}],
}}


@pytest.fixture
def doc():
    return copy.deepcopy(DOC)


@pytest.fixture
def body(doc):
    return doc["semantic_annotations"]


def proposal(kind, target, value, **extra):
    return {"id": proposal_id(kind, target, value), "kind": kind, "target": target, "value": value,
            "by": "alice", "signal": "human", "date": "2026-12-24", "status": "pending", **extra}


def test_the_schema_is_valid_and_shares_its_defs_with_the_layer():
    jsonschema.Draft202012Validator.check_schema(ANNOTATIONS_SCHEMA)
    for name in ("proposal", "dialect_sql"):
        assert ANNOTATIONS_SCHEMA["$defs"][name] == LAYER_SCHEMA["$defs"][name], name


def test_the_full_document_validates_alone_and_against_its_base(doc):
    assert validate_document(BASE).ok, validate_document(BASE).errors
    for r in (validate_annotations(doc), validate_annotations(doc, BASE)):
        assert r.errors == [] and r.warnings == []


@pytest.mark.parametrize("field,value", [
    ("required_filters", [FILTER]), ("enforcement", "required"),
    ("deprecation", {"replacement": "x"}), ("foreign_key", {"references": "a.b"}),
    ("semantic_type", "identifier"), ("entity_role", "dimension"), ("table_type", "fact"),
    ("access_filters", []), ("pii", True), ("lifecycle", "certified"), ("confidence", 1.0),
    ("provenance", []), ("conflicts", []), ("avoid", []), ("type", "simple"), ("measure", "a.b"),
])
@pytest.mark.parametrize("where", ["document", "table", "column", "metric", "routing"])
def test_a_field_the_matrix_forbids_does_not_exist_anywhere(doc, body, where, field, value):
    row = {"document": body, "table": body["tables"][0], "column": body["tables"][0]["columns"][0],
           "metric": body["metrics"][0], "routing": body["routing"][0]}[where]
    row[field] = value
    errors = validate_annotations(doc).errors
    assert len(errors) == 1 and f"'{field}'" in errors[0], errors


@pytest.mark.parametrize("section,field", [
    ("advisory_filters", "enforcement"), ("advisory_filters", "scope"),
    ("common_queries", "verified"), ("common_queries", "source"),
])
def test_what_the_consumer_fixes_cannot_be_written(doc, body, section, field):
    body["tables"][0][section][0][field] = "x"
    errors = validate_annotations(doc).errors
    assert len(errors) == 1 and f"'{field}'" in errors[0], errors


def test_usage_notes_are_bounded(doc, body):
    body["tables"][0]["usage_notes"] = ["n"] * 11
    assert not validate_annotations(doc).ok
    body["tables"][0]["usage_notes"] = ["n" * 221]
    assert not validate_annotations(doc).ok
    body["tables"][0]["usage_notes"] = ["n" * 220] * 10
    assert validate_annotations(doc).ok


def test_routing_needs_a_table_to_use(doc, body):
    body["routing"][0]["use"] = []
    assert not validate_annotations(doc).ok


def test_the_wrong_base_is_refused_with_both_names(doc, body):
    body["base"]["name"] = "globex"
    r = validate_annotations(doc, BASE)
    assert len(r.errors) == 1 and "globex" in r.errors[0] and "acme" in r.errors[0]
    assert r.warnings == []


def test_the_wrong_warehouse_is_refused_and_an_unrecorded_one_is_a_warning(doc, body):
    body["base"]["warehouse"] = "duckdb:other"
    r = validate_annotations(doc, BASE)
    assert len(r.errors) == 1 and "duckdb:other" in r.errors[0] and "duckdb:acme" in r.errors[0]
    del body["base"]["warehouse"]
    assert validate_annotations(doc, BASE).warnings == []
    body["base"]["warehouse"] = "duckdb:acme"
    silent = copy.deepcopy(BASE)
    del silent["semantic_layer"]["warehouse"]
    r = validate_annotations(doc, silent)
    assert r.ok and len(r.warnings) == 1 and "not compared" in r.warnings[0]


def test_a_ref_the_base_lacks_is_a_warning_and_not_an_error(doc, body):
    body["tables"].append({"ref": "gone", "columns": [{"ref": "x"}]})
    body["tables"][0]["columns"].append({"ref": "old_col"})
    body["metrics"].append({"ref": "old_metric"})
    body["routing"][0]["use"].append("gone")
    fk = {"references": "gone.id"}
    body["proposals"] = [proposal("table_type", "gone_too", {"table_type": "fact"}),
                         proposal("foreign_key", "ord_hdr.status", fk)]
    r = validate_annotations(doc, BASE)
    assert r.errors == []
    assert sorted(r.warnings) == sorted(
        f"base_missing: {x}" for x in ("gone", "ord_hdr.old_col", "old_metric", "gone_too", "gone.id"))


def test_proposals_are_checked_with_and_without_a_base(doc, body):
    body["proposals"] = [proposal("required_filter", "ord_hdr", FILTER)]
    assert validate_annotations(doc).ok and validate_annotations(doc, BASE).ok
    body["proposals"][0]["id"] = "p-00000000"
    assert any("id does not match" in e for e in validate_annotations(doc).errors)
    body["proposals"] = [proposal("required_filter", "ord_hdr", {"expr": "x"})]
    assert any("'enforcement'" in e for e in validate_annotations(doc).errors)
    body["proposals"] = [proposal("required_filter", "ord_hdr.status", FILTER)]
    assert any("is a column" in e for e in validate_annotations(doc, BASE).errors)


def test_a_proposed_metric_the_base_has_since_gained_is_a_warning(doc, body):
    body["proposals"] = [proposal("metric", "metrics/net_revenue",
                                  BASE["semantic_layer"]["metrics"][0])]
    r = validate_annotations(doc, BASE)
    assert r.ok and len(r.warnings) == 1 and "already exists" in r.warnings[0]


def test_neither_validator_accepts_the_other_kind_of_document(doc):
    assert any("'semantic_layer' is a required" in e for e in validate_document(doc).errors)
    assert any("'semantic_annotations' is a required" in e for e in validate_annotations(BASE).errors)


# --- from files -------------------------------------------------------------

def _write(path, document):
    path.write_text(yaml.safe_dump(document))
    return path


def test_validate_any_picks_by_top_level_key(tmp_path, doc, body):
    base, notes = _write(tmp_path / "acme.yaml", BASE), _write(tmp_path / "notes.yaml", doc)
    assert validate_any(base).ok and validate_any(base, base).ok
    assert validate_any(notes).ok and validate_any(notes, base).ok
    body["base"]["name"] = "globex"
    _write(notes, doc)
    assert validate_any(notes).ok
    assert not validate_any(notes, base).ok


def test_validate_any_reports_files_it_cannot_use(tmp_path, doc):
    notes, missing = _write(tmp_path / "notes.yaml", doc), tmp_path / "none.yaml"
    assert "file not found" in validate_any(missing).errors[0]
    assert validate_any(notes, missing).errors == [f"base: file not found: {missing}"]
    assert "is not a semantic layer document" in validate_any(notes, notes).errors[0]
    broken = copy.deepcopy(BASE)
    del broken["semantic_layer"]["tables"][0]["name"]
    r = validate_any(notes, _write(tmp_path / "broken.yaml", broken))
    assert "is not valid" in r.errors[0]
    (tmp_path / "list.yaml").write_text("- a\n")
    assert validate_any(tmp_path / "list.yaml").errors == ["document is not a mapping"]


def test_refs_over_a_hub_are_qualified_by_member(tmp_path, doc, body):
    _write(tmp_path / "acme.yaml", BASE)
    hub = _write(tmp_path / "hub.yaml", {"semantic_layer": {
        "spec_version": "0.7.0", "name": "group", "members": [{"name": "acme", "path": "acme.yaml"}]}})
    assert validate_file(hub).ok, validate_file(hub).errors
    body["base"] = {"name": "group"}
    body["tables"][0]["ref"] = "acme/ord_hdr"
    body["metrics"][0]["ref"] = "acme/net_revenue"
    body["routing"][0]["use"] = ["acme/fct_orders_daily"]
    body["proposals"] = [proposal("required_filter", "acme/ord_hdr", FILTER)]
    r = validate_any(_write(tmp_path / "notes.yaml", doc), hub)
    assert r.ok and r.warnings == [], (r.errors, r.warnings)
    body["tables"][0]["ref"] = "ord_hdr"
    r = validate_any(_write(tmp_path / "notes.yaml", doc), hub)
    assert r.ok and r.warnings == ["base_missing: ord_hdr"]


def test_a_hub_that_cannot_be_resolved_is_reported(tmp_path, doc):
    hub = _write(tmp_path / "hub.yaml", {"semantic_layer": {
        "spec_version": "0.7.0", "name": "acme", "members": [{"name": "x", "path": "x.yaml"}]}})
    r = validate_any(_write(tmp_path / "notes.yaml", doc), hub)
    assert len(r.errors) == 1 and "member 'x'" in r.errors[0]
