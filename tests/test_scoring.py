"""Benchmark scoring: projection-tolerant row matching must stay cheap on wide results."""

import time

from semlayer.cq.answer import _rows_match, _score_scalar


def test_extra_columns_and_reordering_are_tolerated():
    expected = [("CALL", 10), ("STORE", 20)]
    got = [(10, "Call Center", "CALL", "x"), (20, "Physical Store", "STORE", "y")]
    assert _rows_match(got, expected)


def test_missing_column_or_row_is_not_tolerated():
    assert not _rows_match([("CALL",), ("STORE",)], [("CALL", 10), ("STORE", 20)])
    assert not _rows_match([("CALL", 10)], [("CALL", 10), ("STORE", 20)])


def test_labels_resolve_to_codes():
    labels = {"Call Center": "CALL"}
    assert _rows_match([("Call Center", 10)], [("CALL", 10)], labels)


def test_wide_result_does_not_explode():
    expected = [(i, i * 2.0, f"k{i}", i % 3, i % 5, i % 7, i % 11) for i in range(300)]
    got = [(f"noise{i}", i % 3, i, i % 11, i * 2.0, i % 5, "z", i % 7, f"k{i}", i)
           for i in range(300)]
    t = time.perf_counter()
    assert _rows_match(got, expected)
    assert time.perf_counter() - t < 2.0


def test_scalar_any_column_single_row():
    ok, _ = _score_scalar([("total", 14621503.3)], [(14621503.3,)], 0.01)
    assert ok
    ok, _ = _score_scalar([(1,), (2,)], [(1,)], 0.01)
    assert not ok


def test_query_watchdog_interrupts_runaway_sql(monkeypatch):
    import duckdb

    from semlayer.cq import answer
    monkeypatch.setattr(answer, "QUERY_TIMEOUT_S", 1.0)
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE t AS SELECT range AS i FROM range(2000000)")
    t = time.perf_counter()
    try:
        answer._execute(con, "SELECT count(*) FROM t a, t b, t c")
        raise AssertionError("runaway query was not interrupted")
    except Exception as e:  # duckdb raises its own InterruptException
        assert "nterrupt" in str(e)
    assert time.perf_counter() - t < 10
    assert answer._execute(con, "SELECT count(*) FROM t") == [(2000000,)]


def test_table_type_is_scored_and_reported_directionally():
    """table_type must be in the Score, and its two error directions separated.

    It was unscored until 2026-10-11 and computed only by
    fixtures/coverage_audit.py, so a classifier sitting at 0.65 corpus-wide
    never appeared in any gate. The directions are not equally costly: a
    dimension called a fact produces spurious metrics that land in the review
    queue for a human to reject, while a fact called a dimension produces
    nothing and silently drops the table out of aggregate reconciliation.
    """
    from semlayer.scoring import score_types

    def doc(types):
        return {"semantic_layer": {"tables": [
            {"name": n, "table_type": t, "columns": [
                {"name": "c", "semantic_type": "identifier", "entity_role": "primary_key"}]}
            for n, t in types.items()]}}

    gold = doc({"a": "dimension", "b": "fact", "c": "dimension"})
    draft = doc({"a": "fact", "b": "dimension", "c": "dimension"})
    s = score_types(draft, gold)
    assert s.n_tables == 3
    assert s.table_type_accuracy == 1 / 3
    assert s.dim_called_fact == 1
    assert s.fact_called_dim == 1
    assert len(s.table_type_confusions) == 2


def test_strict_role_accuracy_exposes_key_confusions_leniency_credits():
    """The lenient role metric credits primary/unique/natural key confusions.

    Reasonable while nothing emitted `natural_key`, and misleading once
    something did: on tpcds_clean the lenient number moved +0.009 when the
    detector landed while the strict number moved +0.054, because the leniency
    had been crediting the very confusion the fix removed. Reported alongside
    rather than replacing, so no published number moves.
    """
    from semlayer.scoring import score_types

    def doc(role):
        return {"semantic_layer": {"tables": [{"name": "t", "columns": [
            {"name": "c", "semantic_type": "identifier", "entity_role": role}]}]}}

    gold = doc("natural_key")
    adjacent = score_types(doc("unique_key"), gold)
    assert adjacent.role_accuracy == 1.0        # credited as adjacent
    assert adjacent.role_accuracy_strict == 0.0  # and visibly not exact

    exact = score_types(doc("natural_key"), gold)
    assert exact.role_accuracy == exact.role_accuracy_strict == 1.0


def test_aggregations_are_scored_and_the_costly_direction_is_separated():
    """`aggregations` must be in the Score, with its two error directions apart.

    It went unscored until 2026-12-25, which is how the engine summed a price
    per unit while every gold fixture recorded that column as avg/min/max: the
    acceptance criterion was written down and never compared, and the bug
    reached a user as a metric called `total_unit_price`.

    The directions are not equally costly, and less so here than for
    table_type. A rate called additive mints a metric that returns a
    confidently wrong number with nothing to notice. An additive column called
    a rate only loses a metric, which someone sees is missing.
    """
    from semlayer.scoring import score_types

    def doc(aggs):
        return {"semantic_layer": {"tables": [{"name": "t", "columns": [
            {"name": n, "semantic_type": "monetary_value", "entity_role": "measure",
             "aggregations": a} for n, a in aggs.items()]}]}}

    SUM = {"allowed": ["sum", "avg", "min", "max"], "default": "sum"}
    AVG = {"allowed": ["avg", "min", "max"], "default": "avg"}

    gold = doc({"amount": SUM, "unit_price": AVG, "qty": SUM})
    draft = doc({"amount": SUM, "unit_price": SUM, "qty": AVG})
    s = score_types(draft, gold)

    assert s.n_measures == 3
    assert s.agg_default_accuracy == 1 / 3
    assert s.additivity_accuracy == 1 / 3
    assert s.rate_called_additive == 1, "summing unit_price is the expensive error"
    assert s.additive_called_rate == 1, "and the cheap one is counted apart"
    assert ("t.unit_price", "sum", "avg") in s.agg_default_confusions


def test_a_measure_the_draft_never_classified_counts_as_wrong():
    """Omitting the block is a failure, not an absence to skip over.

    Skipping it would restore the exact blindness the scorer exists to remove:
    an engine that emits no `aggregations` at all would score 1.000.
    """
    from semlayer.scoring import score_types

    def doc(agg):
        col = {"name": "unit_price", "semantic_type": "monetary_value",
               "entity_role": "measure"}
        if agg is not None:
            col["aggregations"] = agg
        return {"semantic_layer": {"tables": [{"name": "t", "columns": [col]}]}}

    gold = doc({"allowed": ["avg", "min", "max"], "default": "avg"})
    s = score_types(doc(None), gold)
    assert s.n_measures == 1
    assert s.agg_default_accuracy == 0.0
    assert s.additivity_accuracy == 0.0, "an unclassified measure is not additive-correct"
    assert s.unclassified_measures == 1
    assert s.rate_called_additive == 0, "it mints no metric, so it is neither direction"
    assert s.additive_called_rate == 0
    assert s.agg_default_confusions == [("t.unit_price", None, "avg")]


def test_allowed_is_reported_not_gated_because_the_golds_disagree():
    """`allowed` differs by notation across fixtures, so it cannot be a gate.

    Of the 15 non-additive gold columns, 6 omit `sum` from `allowed`
    (messy_mart, collision_heavy) and 9 keep it (tpcds_clean, multi_tenant,
    self_ref); the engine lists `count` for additive measures where most golds
    do not. Both are notation, not disagreement about the column, so they are
    counted as convention-only rather than scored as error.
    """
    from semlayer.scoring import score_types

    def doc(allowed, default):
        return {"semantic_layer": {"tables": [{"name": "t", "columns": [
            {"name": "unit_price", "semantic_type": "monetary_value",
             "entity_role": "measure",
             "aggregations": {"allowed": allowed, "default": default}}]}]}}

    # the gold split: same default, differs only on listing `sum`
    s = score_types(doc(["avg", "min", "max"], "avg"),
                    doc(["sum", "avg", "min", "max"], "avg"))
    assert s.agg_default_accuracy == 1.0, "the verdict agrees"
    assert s.additivity_accuracy == 1.0
    assert s.agg_allowed_exact == 0.0, "and the notation does not"
    assert s.agg_allowed_convention_only == 1

    # a real disagreement about the column is NOT excused as convention
    s2 = score_types(doc(["avg"], "avg"), doc(["avg", "min", "max"], "avg"))
    assert s2.agg_allowed_convention_only == 0
