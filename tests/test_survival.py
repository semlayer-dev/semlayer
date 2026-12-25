"""What people said about a layer, after the warehouse is read again.

The annotations fixture is promoted into the messy_mart gold, one proposal is
accepted, and a fresh inference of the same warehouse is folded in. The fresh
inference knows nothing of any of it, so whatever is missing afterwards was
lost by the merge.
"""

import copy
from pathlib import Path

import pytest

from semlayer import knowledge as k
from semlayer import overlay, review
from semlayer.annotate import annotate
from semlayer.context import load_context
from semlayer.merge import merge_layer
from semlayer.pipeline import infer, open_source_from_uri
from semlayer.validate import load_document, validate_annotations, validate_document

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
ALICE = FIXTURES / "annotations" / "messy_mart.alice.yaml"
NOT_CANCELLED = {"expr": "sts_cd <> 'X'", "enforcement": "required", "scope": "measures",
                 "reason": "Revenue never counts cancelled orders."}


@pytest.fixture(scope="module")
def inferred():
    """messy_mart read by the engine alone, once for the module."""
    built = FIXTURES / "build" / "messy_mart.duckdb"
    if not built.is_file():
        pytest.skip("fixtures not built: python fixtures/build.py messy_mart")
    return infer(open_source_from_uri(f"duckdb:{built}"), llm=None)


@pytest.fixture
def incoming(inferred):
    """The re-inference, with a model's words where people have already written some."""
    doc = copy.deepcopy(inferred)
    store = _table(doc, "store_dim")
    store["description"] = "Store dimension."
    store["knowledge"] = {"usage_notes": ["One row per store."]}
    _column(doc, "ord_hdr", "rep_id")["description"] = "Sales rep identifier."
    return doc


@pytest.fixture
def base():
    """The gold after promotion, a document, an agent's note, a remark and a verdict."""
    doc = load_document(FIXTURES / "golds" / "messy_mart.yaml")
    sl = doc["semantic_layer"]
    sl["spec_version"] = k.SPEC_VERSION
    sl.update(load_document(FIXTURES / "annotations" / "messy_mart.proposals.yaml"))
    overlay.promote(doc, load_document(ALICE))
    annotate(doc, load_context([str(FIXTURES / "context" / "messy_mart_dictionary.csv")]))
    k.note(doc, "ord_rtn", "Returns post on the day they are received.",
           k.Signer("assistant", "agent"))
    asked, _ = review.group(review.collect(doc), doc)
    review.set_author("raffi")
    try:
        mine = next(q for q in asked if q.key == _accepted(doc)["id"])
        assert review.answer(doc, mine, "accept") == 1
        other = next(q for q in asked if q.kind == "proposal" and q.key != mine.key)
        review.say(doc, other, "Asked the warehouse team, waiting to hear.")
    finally:
        review.set_author(None)
    assert validate_document(doc).errors == []
    return doc


def _accepted(doc):
    return next(p for p in doc["semantic_layer"]["proposals"] if p["by"] == "alice")


def _table(doc, name):
    return next(t for t in doc["semantic_layer"]["tables"] if t["name"] == name)


def _column(doc, table, name):
    return next(c for c in _table(doc, table)["columns"] if c["name"] == name)


def _objects(doc):
    """Every object a statement can be written on, by reference."""
    sl = doc["semantic_layer"]
    for t in sl["tables"]:
        yield t["name"], t
        for c in t["columns"]:
            yield f"{t['name']}.{c['name']}", c
    for m in sl["metrics"]:
        yield f"metrics/{m['name']}", m
    for r in sl["repo_knowledge"]["routing"]:
        yield f"routing/{r['intent']}", r


def _authored(doc):
    """{(object, field): (value, who signed it)} for every field somebody wrote."""
    out = {}
    for ref, obj in _objects(doc):
        for p in obj.get("provenance") or []:
            if p.get("field") and p["signal"] in ("human", "agent", "docs"):
                key = p["field"]
                value = obj.get(key, (obj.get("knowledge") or {}).get(key))
                signed = [e for e in obj["provenance"] if e.get("field") == key]
                out[ref, key] = copy.deepcopy((value, signed))
    return out


def test_the_starting_point_has_something_of_every_kind_to_lose(base):
    wrote = _authored(base)
    assert {ref for ref, _ in wrote} >= {
        "ord_hdr", "ord_hdr.rep_id", "store_dim", "store_dim.open_dt", "ord_rtn",
        "metrics/total_order_revenue", "dept_dim.dept_cd", "cust_addr.line1"}
    assert {field for _, field in wrote} >= {
        "description", "ai_context", "synonyms", "usage_notes", "required_filters",
        "common_queries"}
    assert {e["signal"] for _, signed in wrote.values() for e in signed} >= {
        "human", "agent", "docs"}
    assert all(value for value, _ in wrote.values())


def test_a_reinference_loses_nothing_anybody_wrote(base, incoming):
    before, wrote = copy.deepcopy(base["semantic_layer"]), _authored(base)
    report = merge_layer(base, incoming)
    after = base["semantic_layer"]
    assert validate_document(base).errors == []
    # it did fold something in, so what stands was held and not merely unread
    assert "store_dim" in report.tables_updated and len(report.columns_updated) > 50

    assert after["proposals"] == before["proposals"]
    assert after["review_notes"] == before["review_notes"] and after["review_notes"]
    assert after["repo_knowledge"] == before["repo_knowledge"]
    now = _authored(base)
    for key, held in wrote.items():
        assert now.get(key) == held, key
    assert "store_dim (description)" in report.authored


def test_the_accepted_filter_stands_beside_the_advisory_one(base, incoming):
    merge_layer(base, incoming)
    orders = _table(base, "ord_hdr")
    assert orders["lifecycle"] == "reviewed"
    filters = orders["knowledge"]["required_filters"]
    assert NOT_CANCELLED in filters
    assert [f["enforcement"] for f in filters] == ["advisory", "required"]
    p = _accepted(base)
    assert (p["status"], p["decided_by"]) == ("accepted", "raffi")


def test_merging_and_promoting_again_change_nothing(base, incoming):
    merge_layer(base, copy.deepcopy(incoming))
    once = copy.deepcopy(base)
    merge_layer(base, incoming)
    assert _authored(base) == _authored(once)
    report = overlay.promote(base, load_document(ALICE))
    assert not report.changed
    assert {p["status"] for p in report.proposals_known} == {"accepted", "rejected"}


def test_once_promoted_the_authors_own_file_adds_nothing(base):
    """Otherwise every note they handed over would be read twice, and still look private."""
    view, missing = overlay.compose(base, load_document(ALICE))
    assert missing == ["cust_loyalty"]
    assert [ref for ref, obj in _objects(view) if "_private" in obj] == []
    assert _table(view, "ord_hdr")["ai_context"] == _table(base, "ord_hdr")["ai_context"]


def test_a_dropped_column_is_orphaned_and_its_note_kept(base, incoming):
    """The layer keeps the column and its words as a record; the reader's own row is reported."""
    orders = _table(incoming, "ord_hdr")
    orders["columns"] = [c for c in orders["columns"] if c["name"] != "rep_id"]
    said = _authored(base)["ord_hdr.rep_id", "description"]
    report = merge_layer(base, incoming)
    assert report.orphaned == ["ord_hdr.rep_id"]
    assert _column(base, "ord_hdr", "rep_id")["lifecycle"] == "orphaned"
    assert _authored(base)["ord_hdr.rep_id", "description"] == said

    alice = load_document(ALICE)
    untouched = copy.deepcopy(alice)
    view, missing = overlay.compose(base, alice)
    assert missing == ["ord_hdr.rep_id", "cust_loyalty"]
    assert "_private" not in _column(view, "ord_hdr", "rep_id")
    assert validate_annotations(alice, base).warnings == [
        "base_missing: ord_hdr.rep_id", "base_missing: cust_loyalty"]
    assert overlay.promote(base, alice).base_missing == ["ord_hdr.rep_id", "cust_loyalty"]
    assert alice == untouched


def test_a_dropped_table_is_missing_to_the_annotations_too(base):
    _table(base, "store_dim")["lifecycle"] = "orphaned"
    view, missing = overlay.compose(base, load_document(ALICE))
    assert missing == ["store_dim", "cust_loyalty"]
    assert "_private" not in _table(view, "store_dim")


def test_a_proposal_about_an_orphaned_table_is_not_promoted(base):
    alice = load_document(ALICE)
    base["semantic_layer"]["proposals"] = []
    _table(base, "ord_hdr")["lifecycle"] = "orphaned"
    report = overlay.promote(base, alice)
    assert report.proposals_added == [] and "ord_hdr" in report.base_missing
