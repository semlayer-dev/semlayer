"""Folding a copy somebody edited back into the layer it was made from."""

import copy

import pytest
import yaml
from test_merge_authored import _col, _entry, _shop, _table, _valid

from semlayer import knowledge as k
from semlayer import review
from semlayer.cli import main
from semlayer.diff import diff_layers
from semlayer.merge import merge_layer, render_report
from semlayer.validate import validate_document


def _fold(base, fork):
    return merge_layer(base, fork, policy="edit")


def _verdict(doc, kind, verdict, by="bob"):
    (q,) = [q for q in review.group(review.collect(doc), doc)[0] if q.kind == kind]
    review.set_author(by)
    try:
        review.answer(doc, q, verdict)
    finally:
        review.set_author(None)


def test_an_unknown_policy_is_refused():
    with pytest.raises(ValueError, match="edit"):
        merge_layer(_shop(), _shop(), policy="ours")


@pytest.mark.parametrize("signal", ["human", "agent"])
@pytest.mark.parametrize("lifecycle", ["inferred", "reviewed", "certified"])
def test_a_signed_field_replaces_whatever_the_base_lifecycle(lifecycle, signal):
    base, fork = _shop(), _shop()
    _table(base)["lifecycle"] = lifecycle
    _table(fork).update(description="Better.", provenance=[_entry(signal, "description")])
    report = _fold(base, fork)
    t = _table(base)
    assert t["description"] == "Better." and t["lifecycle"] == lifecycle
    assert t["provenance"] == [_entry(signal, "description")] and "conflicts" not in t
    assert report.over_reviewed == ([] if lifecycle == "inferred" else ["orders (description)"])
    _valid(base)


@pytest.mark.parametrize("signal", ["llm", "docs", None])
def test_what_nobody_signed_is_left_and_reported(signal):
    base, fork = _shop(), _shop()
    _col(base, "amt")["description"] = "Net."
    _col(fork, "amt").update(description="Gross.", lifecycle="certified", sql_type="FLOAT")
    if signal:
        _col(fork, "amt")["provenance"] = [_entry(signal, "description")]
    before = copy.deepcopy(base)
    report = _fold(base, fork)
    assert base == before and report.touched == 0
    assert report.unsigned == ["orders.amt (description)", "orders.amt (lifecycle)"]
    assert "nobody signed it" in render_report(report)


def test_a_signature_covers_its_own_field_only():
    base, fork = _shop(), _shop()
    _table(fork).update(description="Better.", ai_context="Reworded.",
                        provenance=[_entry("human", "description")])
    report = _fold(base, fork)
    assert _table(base)["ai_context"] == "Loaded nightly."
    assert report.unsigned == ["orders (ai_context)"]


def test_absence_means_nothing():
    base = _shop()
    before = copy.deepcopy(base)
    fork = {"semantic_layer": {"spec_version": "0.7.0", "name": "shop", "tables": [
        {"name": "orders", "source": "main.orders", "columns": [
            {"name": "amt", "sql_type": "DECIMAL", "description": "Gross.",
             "provenance": [_entry("human", None)]}]}]}}
    report = _fold(base, fork)
    assert not report.orphaned and report.columns_updated == ["orders.amt"]
    assert [(c.where, c.field) for c in diff_layers(before, base)] == [
        ("orders.amt", "description"), ("orders.amt", "provenance")]


@pytest.mark.parametrize("was,to,ends", [
    ("inferred", "reviewed", "reviewed"), ("reviewed", "certified", "certified"),
    ("certified", "reviewed", "certified"), ("reviewed", "inferred", "reviewed"),
    ("orphaned", "certified", "orphaned"), ("reviewed", "orphaned", "reviewed"),
    ("deprecated", "certified", "deprecated")])
def test_lifecycle_only_moves_up(was, to, ends):
    base, fork = _shop(), _shop()
    _table(base)["lifecycle"], _table(fork)["lifecycle"] = was, to
    _fold(base, fork)
    assert _table(base)["lifecycle"] == ends


def test_statements_and_verdicts_made_in_a_copy_arrive_whole():
    base = _shop()
    _col(base, "shop_id").update(aggregations={"allowed": ["sum"], "default": "sum"},
                                 confidence=0.5, provenance=[
                                     {"signal": "naming", "detail": "REVIEW-QUEUED: shops.id?"}])
    fork = copy.deepcopy(base)
    k.fk(fork, "orders.shop_id", "shops.id", "ana")
    k.deprecate(fork, "daily", "orders", "stale", "ana")
    k.filter_rule(fork, "orders", "amt > 0", "refunds", required=True, by="ana")
    k.route(fork, "shop count", ["shops"], [], "ana")
    k.metric(fork, "orders_n", {"type": "simple", "measure": "orders.id", "agg": "count"}, "ana")
    _verdict(fork, "llm_guess_enum", "reject")
    _valid(fork)
    report = _fold(base, fork)
    assert diff_layers(fork, base) == [] and not report.unsigned
    assert "enum_values" not in _col(base, "sts")
    c = _col(base, "shop_id")
    assert "aggregations" not in c and "confidence" not in c
    assert not any("REVIEW-QUEUED" in p["detail"] for p in c["provenance"])
    _valid(base)


def test_folding_twice_changes_nothing_more():
    base, fork = _shop(), _shop()
    k.note(base, "orders", "From the base.", "bob")
    k.note(fork, "orders", "From the copy.", "ana")
    k.describe(fork, "orders", "Better.", "ana")
    _fold(base, copy.deepcopy(fork))
    after = copy.deepcopy(base)
    assert _fold(base, fork).touched == 0 and base == after


def test_notes_from_both_sides_are_kept():
    base, fork = _shop(), _shop()
    k.note(base, "orders", "From the base.", "bob")
    k.note(fork, "orders", "From the copy.", "ana")
    report = _fold(base, fork)
    assert _table(base)["knowledge"]["usage_notes"] == [
        "Times are UTC.", "From the copy.", "From the base."]
    assert {p["by"] for p in _table(base)["provenance"]} == {"ana", "bob"}
    assert report.both_edited == ["orders (usage_notes)"]


def test_an_old_copy_does_not_undo_a_later_edit():
    base = _shop()
    k.describe(base, "orders.amt", "Net.", "ana")
    fork = copy.deepcopy(base)
    k.describe(base, "orders.amt", "Gross.", "bob")
    k.note(fork, "orders", "Closes on the 5th.", "ana")
    report = _fold(base, fork)
    assert _col(base, "amt")["description"] == "Gross."
    assert report.newer_in_base == ["orders.amt (description)"]


def test_a_hand_edit_on_a_field_already_signed_is_taken():
    base = _shop()
    k.describe(base, "orders.amt", "Net.", "ana")
    fork = copy.deepcopy(base)
    _col(fork, "amt")["description"] = "Net of tax."
    _fold(base, fork)
    assert _col(base, "amt")["description"] == "Net of tax."


def test_an_old_verdict_vouches_for_a_reviewed_object_but_not_an_inferred_one():
    for lifecycle, ends in (("reviewed", "Copy."), ("inferred", "Base.")):
        base, fork = _shop(), _shop()
        for doc, text in ((base, "Base."), (fork, "Copy.")):
            _table(doc).update(description=text, lifecycle=lifecycle,
                               provenance=[{"signal": "human", "detail": "accept"}])
        _fold(base, fork)
        assert _table(base)["description"] == ends


def test_a_verdict_does_not_erase_what_the_base_learned_since():
    base, fork = _shop(), _shop()
    _col(fork, "sts").pop("enum_values")
    _col(fork, "sts").update(lifecycle="reviewed", provenance=[_entry("human", "semantic_type")])
    _col(base, "sts")["enum_values"][0]["decode_source"] = "dictionary_join"
    _fold(base, fork)
    assert _col(base, "sts")["enum_values"] and _col(base, "sts")["lifecycle"] == "reviewed"


def test_objects_only_the_copy_has_are_added():
    base, fork = _shop(), _shop()
    sl = fork["semantic_layer"]
    sl["tables"].append({"name": "refunds", "source": "main.refunds",
                         "columns": [{"name": "id", "sql_type": "INTEGER"}]})
    sl["repo_knowledge"]["domains"] = [{"name": "core", "tables": ["orders"]}]
    sl["calendar"] = {"fiscal_year_start_month": 2}
    sl["review_notes"] = [{"date": "2026-12-24", "signal": "human", "question": "q-1", "note": "n"}]
    report = _fold(base, fork)
    assert diff_layers(fork, base) == [] and report.tables_added == ["refunds"]
    assert report.objects_added == ["domains/core", "semantic_layer (calendar)", "review_notes/q-1"]


def test_a_routing_table_tried_out_in_a_copy():
    base, fork = _shop(), _shop()
    fork["semantic_layer"]["repo_knowledge"]["routing"][0].update(
        intent="Daily sales", use=["orders"], avoid=[], provenance=[_entry("human", None)])
    for p in fork["semantic_layer"]["repo_knowledge"]["routing"][0]["provenance"]:
        p.pop("field")
    report = _fold(base, fork)
    (entry,) = base["semantic_layer"]["repo_knowledge"]["routing"]
    assert entry["use"] == ["orders"] and report.objects_updated == ["routing: daily sales"]


def test_a_decision_on_a_pending_proposal_is_taken_and_a_decided_one_stands():
    base = _shop()
    k.filter_rule(k.Target.layer(base, suggest=True), "orders", "sts <> 'X'", "never",
                  required=True, by="alice")
    fork = copy.deepcopy(base)
    _verdict(fork, "proposal", "accept")
    late = copy.deepcopy(fork)
    late["semantic_layer"]["proposals"][0]["status"] = "rejected"
    _fold(base, fork)
    assert base["semantic_layer"]["proposals"][0]["status"] == "accepted"
    assert _table(base)["knowledge"]["required_filters"] and _table(base)["lifecycle"] == "reviewed"
    report = _fold(base, late)
    assert base["semantic_layer"]["proposals"][0]["status"] == "accepted"
    assert report.newer_in_base == [f"proposals/{fork['semantic_layer']['proposals'][0]['id']} (status)"]


def test_the_command_folds_a_fork_and_diff_reads_it(tmp_path, capsys):
    base = _shop()
    fork = copy.deepcopy(base)
    k.describe(fork, "orders", "One row per checkout.", "ana")
    k.note(base, "orders", "Closes on the 5th.", "bob")
    paths = {n: str(tmp_path / f"{n}.yaml") for n in ("base", "fork", "out", "other")}
    for n, doc in (("base", base), ("fork", fork)):
        (tmp_path / f"{n}.yaml").write_text(yaml.safe_dump(doc))
    kept = (tmp_path / "base.yaml").read_text()
    assert main(["merge", paths["base"], paths["fork"], "-o", paths["out"]]) == 0
    assert "Tables updated" in capsys.readouterr().out
    assert (tmp_path / "base.yaml").read_text() == kept
    assert "&id" not in (tmp_path / "out.yaml").read_text()
    assert validate_document(yaml.safe_load((tmp_path / "out.yaml").read_text())).ok
    assert main(["diff", paths["base"], paths["out"]]) == 1
    text = capsys.readouterr().out
    assert text.index("- orders: inferred -> reviewed") < text.index("- orders description: changed")
    fork["semantic_layer"]["name"] = "other"
    (tmp_path / "other.yaml").write_text(yaml.safe_dump(fork))
    assert main(["merge", paths["base"], paths["other"], "-o", paths["out"]]) == 2
    assert "not a copy" in capsys.readouterr().err


def test_the_command_can_apply_a_saved_inference(tmp_path):
    base, fresh = _shop(), _shop()
    _table(fresh)["columns"].pop()
    a, b, out = (tmp_path / n for n in ("a.yaml", "b.yaml", "out.yaml"))
    a.write_text(yaml.safe_dump(base))
    b.write_text(yaml.safe_dump(fresh))
    assert main(["merge", str(a), str(b), "-o", str(out), "--policy", "reinfer"]) == 0
    assert _col(yaml.safe_load(out.read_text()), "shop_id")["lifecycle"] == "orphaned"


def test_a_hub_is_refused(tmp_path, capsys):
    (tmp_path / "shop.yaml").write_text(yaml.safe_dump(_shop()))
    hub = tmp_path / "hub.yaml"
    hub.write_text(yaml.safe_dump({"semantic_layer": {
        "spec_version": "0.7.0", "name": "hub",
        "members": [{"name": "shop", "path": "shop.yaml"}]}}))
    assert main(["merge", str(hub), str(hub), "-o", str(tmp_path / "o.yaml")]) == 2
    assert "hub" in capsys.readouterr().err


def test_a_fork_of_the_messy_mart_edited_on_both_sides():
    from pathlib import Path

    gold = Path(__file__).parent.parent / "fixtures" / "golds" / "messy_mart.yaml"
    was = yaml.safe_load(gold.read_text())
    base, fork = copy.deepcopy(was), copy.deepcopy(was)
    k.note(base, "ord_hdr", "Finance closes on the 5th.", "bob")
    k.describe(fork, "ord_hdr", "One row per order, cancelled ones included.", "ana")
    k.fk(fork, "ord_hdr.cust_id", "cust_mstr.cust_id", "ana")
    report = _fold(base, fork)
    assert not report.orphaned
    changes = diff_layers(was, base)
    moved = [c.where for c in changes if c.kind == "lifecycle"]
    assert moved == ["ord_hdr.cust_id", "relationships/ord_hdr_to_cust_mstr"]
    assert moved == [c.where for c in changes[:2]]
    assert {c.where.split(".")[0].split("/")[0] for c in changes} <= {
        "ord_hdr", "relationships", "semantic_layer"}
    assert "Finance closes on the 5th." in _table(base, "ord_hdr")["knowledge"]["usage_notes"]
    _valid(base)
