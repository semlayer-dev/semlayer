"""The annotations fixture says everything an annotations document can say.

It exists so that every row the format allows is exercised over a realistic
layer. These tests fail when the format gains a field the fixture does not use.
"""

import json
import runpy
from pathlib import Path

import pytest

from semlayer import knowledge as k
from semlayer import overlay
from semlayer.validate import load_document, validate_annotations, validate_document

OSS = Path(__file__).resolve().parent.parent
GOLD = OSS / "fixtures" / "golds" / "messy_mart.yaml"
ANNOTATIONS = OSS / "fixtures" / "annotations"
SCHEMA = json.loads((OSS / "spec" / "semantic-annotations.schema.json").read_text())


@pytest.fixture
def alice():
    return load_document(ANNOTATIONS / "messy_mart.alice.yaml")


@pytest.fixture
def layer():
    """The gold, with the proposals a reviewed copy of it would carry."""
    doc = load_document(GOLD)
    doc["semantic_layer"]["spec_version"] = k.SPEC_VERSION
    doc["semantic_layer"].update(load_document(ANNOTATIONS / "messy_mart.proposals.yaml"))
    return doc


def _used(rows):
    return {key for r in rows for key, value in r.items() if value}


def test_it_is_valid_and_one_row_names_a_table_that_is_not_there(alice, layer):
    result = validate_annotations(alice, load_document(GOLD))
    assert result.errors == []
    assert result.warnings == ["base_missing: cust_loyalty"]
    assert validate_document(layer).errors == []


@pytest.mark.parametrize("kind", ["table", "column", "metric", "routing"])
def test_every_field_a_row_may_have_is_used(alice, kind):
    sa = alice["semantic_annotations"]
    rows = {"table": sa["tables"], "metric": sa["metrics"], "routing": sa["routing"],
            "column": [c for t in sa["tables"] for c in t.get("columns") or []]}[kind]
    assert _used(rows) == set(SCHEMA["$defs"][f"{kind}_annotation"]["properties"])


def test_every_kind_of_proposal_is_pending_and_one_was_rejected(layer):
    held = layer["semantic_layer"]["proposals"]
    pending = [p for p in held if p["status"] == "pending"]
    kinds = SCHEMA["$defs"]["proposal"]["properties"]["kind"]["enum"]
    assert sorted(p["kind"] for p in pending) == sorted(kinds)
    (rejected,) = [p for p in held if p["status"] != "pending"]
    assert rejected["status"] == "rejected" and rejected["decided_by"] and rejected["note"]


def test_every_pending_proposal_could_be_accepted(alice, layer):
    """A fixture nobody could accept would only ever exercise the refusal."""
    for p in [*layer["semantic_layer"]["proposals"],
              *alice["semantic_annotations"]["proposals"]]:
        assert k.why_not_accept(layer, p) is None, p["id"]


def test_laying_it_over_the_layer_shows_every_row_but_the_missing_one(alice, layer):
    view, missing = overlay.compose(layer, alice)
    assert missing == ["cust_loyalty"]
    sl = view["semantic_layer"]
    tables = {t["name"]: t for t in sl["tables"]}
    assert set(tables["ord_hdr"]["_private"]) == {
        "ai_context", "synonyms", "usage_notes", "required_filters", "common_queries"}
    assert set(tables["store_dim"]["_private"]) == {"description", "usage_notes"}
    assert tables["etl_log"]["_private_hidden"]
    rep = next(c for c in tables["ord_hdr"]["columns"] if c["name"] == "rep_id")
    assert set(rep["_private"]) == {"description", "ai_context", "synonyms"}
    revenue = next(m for m in sl["metrics"] if m["name"] == "total_order_revenue")
    assert set(revenue["_private"]) == {"ai_context", "synonyms"}
    assert sl["repo_knowledge"]["routing"][0]["intent"] == "month-end close"
    assert sl["_private"]["demoted"] == sl["_private"]["dropped"] == []


def test_a_claim_the_owner_already_rejected_is_not_asked_again(alice, layer):
    rejected = next(p["id"] for p in layer["semantic_layer"]["proposals"]
                    if p["status"] == "rejected")
    assert [p["id"] for p in overlay.decided(alice, layer)] == [rejected]
    report = overlay.promote(layer, alice)
    assert [(p["id"], p["status"]) for p in report.proposals_known] == [(rejected, "rejected")]
    assert [p["target"] for p in report.proposals_added] == ["ord_hdr"]


def test_the_coverage_audit_counts_it(capsys):
    script = runpy.run_path(str(OSS / "fixtures" / "coverage_audit.py"))
    per_fixture = script["audit"]()
    k = per_fixture["messy_mart"]["knowledge"]
    assert (k["annotations"]["usage_notes"], k["annotations"]["advisory_filters"]) == (4, 1)
    assert k["base_missing"] == 1 and k["proposals_by_status"] == {"pending": 11, "rejected": 1}
    assert k["proposals_by_kind"]["required_filter"] == 4
    assert per_fixture["fan_trap"]["knowledge"]["annotations"] == {}
    script["report"](per_fixture)
    out = capsys.readouterr().out
    assert "usage_notes authored   4" in out and "base_missing           1" in out
    assert "proposal kinds no fixture has: none" in out
