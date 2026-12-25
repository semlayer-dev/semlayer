# SPDX-License-Identifier: FSL-1.1-ALv2
"""proposals[] on a layer: per-kind value shape, target resolution, content-derived ids."""

import copy
import hashlib
import json
from pathlib import Path

import pytest
import yaml

from semlayer.validate import proposal_id, validate_document, validate_file

OSS = Path(__file__).resolve().parent.parent
FAN_TRAP = yaml.safe_load((OSS / "fixtures" / "golds" / "fan_trap.yaml").read_text())

METRIC = {"name": "avg_weight", "type": "simple", "measure": "shipments.weight_kg", "agg": "avg"}

GOOD = [
    ("required_filter", "orders", {"expr": "order_total > 0", "enforcement": "required"}),
    ("required_filter", "orders", {"expr": {"duckdb": "order_total > 0"}, "enforcement": "advisory",
                                   "scope": "measures", "reason": "refunds"}),
    ("deprecation", "orders", {"replacement": "payments"}),
    ("deprecation", "orders.order_total", {"replacement": "payments.amount", "reason": "net"}),
    ("deprecation", "metrics/order_count", {"replacement": "total_revenue"}),
    ("foreign_key", "payments.order_id", {"references": "orders.order_id"}),
    ("column_type", "payments.method", {"semantic_type": "identifier", "entity_role": "dimension"}),
    ("table_type", "orders", {"table_type": "fact"}),
    ("metric", "metrics/avg_weight", METRIC),
    ("description", "orders", {"text": "One row per order."}),
    ("description", "orders.order_id", {"text": "The order."}),
    ("description", "metrics/total_revenue", {"text": "Gross."}),
    ("routing_avoid", "payments", {"intent": "revenue", "table": "payments", "reason": "cash"}),
    ("enum_decode", "payments.method", {"value": "cc", "meaning": "credit card"}),
    ("enum_decode", "payments.method", {"value": 1, "meaning": "card", "decode_source": "human"}),
]

BAD_VALUE = [
    ("required_filter", "orders", {"enforcement": "required"}, "'expr' is a required property"),
    ("required_filter", "orders", {"expr": "a > 1"}, "'enforcement' is a required property"),
    ("required_filter", "orders", {"expr": "a > 1", "enforcement": "maybe"}, "'maybe'"),
    ("required_filter", "orders", {"expr": "a", "enforcement": "required", "scope": "rows"}, "'rows'"),
    ("required_filter", "orders", {"expr": {"oracle": "a"}, "enforcement": "required"}, "/expr"),
    ("deprecation", "orders", {"reason": "old"}, "'replacement' is a required property"),
    ("deprecation", "orders", {"replacement": "payments", "when": "now"}, "'when'"),
    ("foreign_key", "payments.order_id", {}, "'references' is a required property"),
    ("column_type", "payments.method", {"semantic_type": "identifier"}, "'entity_role'"),
    ("column_type", "payments.method", {"semantic_type": "blob", "entity_role": "dimension"}, "'blob'"),
    ("table_type", "orders", {"table_type": "cube"}, "'cube'"),
    ("metric", "metrics/x", {"name": "x"}, "'type' is a required property"),
    ("metric", "metrics/x", {"name": "x", "type": "simple", "colour": "red"}, "'colour'"),
    ("description", "orders", {"description": "x"}, "'text' is a required property"),
    ("routing_avoid", "payments", {"intent": "revenue", "table": "payments"}, "'reason'"),
    ("enum_decode", "payments.method", {"value": "cc"}, "'meaning' is a required property"),
]

BAD_TARGET = [
    ("required_filter", "ghost", {"expr": "a > 1", "enforcement": "required"}, "does not resolve"),
    ("required_filter", "orders.order_id", {"expr": "a > 1", "enforcement": "required"}, "is a column"),
    ("deprecation", "metrics/ghost", {"replacement": "orders"}, "does not resolve"),
    ("foreign_key", "payments", {"references": "orders.order_id"}, "is a table"),
    ("foreign_key", "payments.order_id", {"references": "orders.ghost"}, "'orders.ghost' does not"),
    ("foreign_key", "payments.order_id", {"references": "orders"}, "references"),
    ("column_type", "orders", {"semantic_type": "identifier", "entity_role": "dimension"}, "is a table"),
    ("table_type", "ghost", {"table_type": "fact"}, "does not resolve"),
    ("description", "orders.ghost", {"text": "x"}, "does not resolve"),
    ("routing_avoid", "ghost", {"intent": "i", "table": "ghost", "reason": "r"}, "does not resolve"),
    ("routing_avoid", "orders", {"intent": "i", "table": "payments", "reason": "r"}, "same table"),
    ("enum_decode", "payments.ghost", {"value": "a", "meaning": "b"}, "does not resolve"),
    ("metric", "metrics/other", METRIC, "the metric it defines"),
    ("metric", "avg_weight", METRIC, "the metric it defines"),
]


def proposal(kind, target, value, **extra):
    return {"id": proposal_id(kind, target, value), "kind": kind, "target": target, "value": value,
            "by": "alice", "signal": "human", "date": "2026-12-24", "status": "pending", **extra}


def errors(*proposals):
    doc = copy.deepcopy(FAN_TRAP)
    doc["semantic_layer"]["proposals"] = list(proposals)
    return validate_document(doc).errors


@pytest.mark.parametrize("kind,target,value", GOOD)
def test_a_well_formed_proposal_validates(kind, target, value):
    assert errors(proposal(kind, target, value)) == []


@pytest.mark.parametrize("kind,target,value,says", BAD_VALUE)
def test_a_value_of_the_wrong_shape_is_one_named_error(kind, target, value, says):
    found = errors(proposal(kind, target, value))
    hits = [e for e in found if f"({kind}): value" in e and says in e]
    assert hits, found


@pytest.mark.parametrize("kind,target,value,says", BAD_TARGET)
def test_a_target_that_does_not_fit_is_an_error(kind, target, value, says):
    found = errors(proposal(kind, target, value))
    assert len(found) == 1 and says in found[0], found


def test_every_kind_in_the_schema_is_covered():
    from semlayer.validate import _PROPOSAL_TARGETS, _PROPOSAL_VALUES, _load_schema
    kinds = set(_load_schema()["$defs"]["proposal"]["properties"]["kind"]["enum"])
    assert kinds == set(_PROPOSAL_VALUES) == set(_PROPOSAL_TARGETS) | {"metric"}
    assert kinds == {g[0] for g in GOOD} == {b[0] for b in BAD_VALUE}


def test_the_id_is_the_documented_hash_and_ignores_key_order():
    value = {"expr": "a > 1", "enforcement": "required"}
    text = 'required_filter|orders|{"enforcement": "required", "expr": "a > 1"}'
    assert proposal_id("required_filter", "orders", value) == (
        "p-" + hashlib.sha1(text.encode()).hexdigest()[:8])
    assert json.loads(text.split("|")[2]) == value


def test_an_id_that_does_not_match_its_content_is_an_error():
    p = proposal("table_type", "orders", {"table_type": "fact"}, id="p-00000000")
    found = errors(p)
    assert len(found) == 1 and "id does not match its content" in found[0]
    assert proposal_id("table_type", "orders", {"table_type": "fact"}) in found[0]


def test_a_malformed_id_is_refused_by_the_schema():
    assert any("does not match" in e for e in
               errors(proposal("table_type", "orders", {"table_type": "fact"}, id="p-XYZ")))


def test_a_duplicate_id_is_an_error():
    p = proposal("table_type", "orders", {"table_type": "fact"})
    found = errors(p, {**p, "by": "bob"})
    assert len(found) == 1 and "duplicate id" in found[0]


def test_a_metric_proposal_must_be_new_until_it_is_decided():
    value = {"name": "total_revenue", "type": "simple", "measure": "orders.order_total", "agg": "sum"}
    p = proposal("metric", "metrics/total_revenue", value)
    assert any("already exists" in e for e in errors(p))
    decided = {"decided_by": "bob", "decided": "2026-12-25"}
    assert errors({**p, "status": "accepted", **decided}) == []
    assert errors({**p, "status": "rejected", **decided}) == []


def test_the_full_record_shape_validates_and_is_closed():
    p = proposal("table_type", "orders", {"table_type": "fact"}, reason="r", evidence=["handbook"],
                 checks=[{"check": "row_share", "result": "measured", "detail": "3.1%"}],
                 decided_by=None, decided=None, note="n")
    assert errors(p) == []
    assert any("'lifecycle'" in e for e in errors({**p, "lifecycle": "proposed"}))
    assert any("'maybe'" in e for e in errors({**p, "status": "maybe"}))


def test_proposed_is_not_a_lifecycle():
    doc = copy.deepcopy(FAN_TRAP)
    doc["semantic_layer"]["tables"][0]["lifecycle"] = "proposed"
    assert not validate_document(doc).ok


def test_provenance_field_and_surfaced_notes_validate_and_0_6_0_still_does():
    doc = copy.deepcopy(FAN_TRAP)
    sl = doc["semantic_layer"]
    sl["spec_version"] = "0.6.0"
    assert validate_document(doc).ok
    sl["spec_version"] = "0.7.0"
    sl["tables"][0]["provenance"] = [{"signal": "docs", "field": "description"}]
    sl["review_notes"] = [{"date": "2026-12-24", "signal": "human", "question": "q-1", "note": "n",
                           "surfaced": True}]
    assert validate_document(doc).ok, validate_document(doc).errors


def test_a_hub_resolves_its_own_bare_names_and_its_members_qualified(tmp_path):
    def layer(name, table, **extra):
        return {"semantic_layer": {"spec_version": "0.7.0", "name": name, "warehouse": "duckdb:w", **extra,
                "tables": [{"name": table, "source": f"{name}.{table}",
                            "columns": [{"name": "k", "sql_type": "INTEGER"}]}]}}

    def write(target):
        hub = layer("acme", "seam", members=[{"name": "finance", "path": "finance.yaml"}],
                    proposals=[proposal("description", target, {"text": "x"})])
        (tmp_path / "hub.yaml").write_text(yaml.safe_dump(hub))
        return validate_file(tmp_path / "hub.yaml")

    (tmp_path / "finance.yaml").write_text(yaml.safe_dump(layer("finance", "gl")))
    for target in ("finance/gl", "finance/gl.k", "seam", "acme/seam"):
        assert write(target).ok, write(target).errors
    assert not write("gl").ok
