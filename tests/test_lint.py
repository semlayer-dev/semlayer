"""Semantic SQL linter: deterministic checks of agent-written SQL against the layer.

Each case is a query the benchmark answerer actually produced (or its fix),
so the linter is tested on the failure modes that cost accuracy, not on
synthetic examples.
"""

import importlib
import sys
from pathlib import Path

import duckdb
import pytest

OSS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(OSS / "fixtures"))

try:
    from dotenv import load_dotenv
    load_dotenv(OSS.parent / ".env")
except ImportError:
    pass

from semlayer import mcp_server  # noqa: E402
from semlayer.lint import lint_sql, render_findings  # noqa: E402
from semlayer.llm.provider import AnthropicProvider, CassetteMiss  # noqa: E402
from semlayer.pipeline import infer  # noqa: E402
from semlayer.source import DuckDBSource  # noqa: E402


@pytest.fixture(scope="module")
def doc(cassette_miss):
    mod = importlib.import_module("generators.messy_mart")
    con = duckdb.connect(":memory:")
    mod.build(con)
    try:
        d = infer(DuckDBSource(con), llm=AnthropicProvider())
    except CassetteMiss as e:
        cassette_miss(e)
    finally:
        con.close()
    return d


def _rules(result: dict) -> set[str]:
    return {f["rule"] for f in result["findings"]}


# ------------------------------------------------------------ clean queries

@pytest.mark.parametrize("sql", [
    "SELECT round(sum(tot_amt), 2) FROM ord_hdr WHERE sts_cd != 'X'",
    "SELECT curr_cd, COUNT(ord_id) FROM ord_hdr GROUP BY curr_cd",  # counts need no filter
    "SELECT date_trunc('month', ord_dt) AS m, sum(tot_amt) FROM ord_hdr "
    "WHERE sts_cd != 'X' GROUP BY m ORDER BY m",  # select alias in GROUP BY
    "SELECT cm.seg_cd, round(sum(o.tot_amt), 2) FROM ord_hdr o JOIN cust_mstr cm "
    "ON o.cust_id = cm.cust_id AND o.ord_dt BETWEEN cm.eff_start_dt "
    "AND COALESCE(cm.eff_end_dt, DATE '9999-12-31') WHERE o.sts_cd != 'X' GROUP BY 1",
    "SELECT COUNT(DISTINCT cust_id) FROM cust_mstr",  # entity count over SCD2
    "WITH ranked AS (SELECT sub_id, mrr_amt, row_number() OVER (PARTITION BY sub_id "
    "ORDER BY evt_dt DESC, evt_id DESC) AS rn FROM sub_evt) "
    "SELECT round(sum(mrr_amt), 2) FROM ranked WHERE rn = 1",  # CTE outputs
    "SELECT round(sum(o.tot_amt), 2) FROM ord_hdr o WHERE o.sts_cd <> 'X' AND o.ord_id IN "
    "(SELECT DISTINCT l.ord_id FROM ord_ln l JOIN ord_rtn r ON l.ord_ln_id = r.ord_ln_id)",
])
def test_clean_sql_has_no_findings(doc, sql):
    r = lint_sql(doc, sql)
    assert r["ok"] and not r["findings"], render_findings(r)


@pytest.mark.parametrize("sql", [
    # inherited rule, semi-join form
    "SELECT sum(line_amt) FROM ord_ln WHERE ord_id IN (SELECT ord_id FROM ord_hdr WHERE sts_cd <> 'X')",
    # inherited rule, join-the-parent form
    "SELECT p.dept_cd, sum(l.line_amt) FROM ord_ln l JOIN prod_ref p ON l.prod_id = p.prod_id "
    "JOIN ord_hdr o ON l.ord_id = o.ord_id WHERE o.sts_cd != 'X' GROUP BY 1",
])
def test_inherited_filter_both_forms_satisfy(doc, sql):
    r = lint_sql(doc, sql)
    assert r["ok"] and not r["findings"], render_findings(r)


@pytest.mark.parametrize("sql", [
    # exactly what compile_metric emits: the filter is parenthesised
    "SELECT SUM(ord_hdr.tot_amt) AS total_tot_amt FROM ord_hdr WHERE (sts_cd <> 'X')",
    # and the same, nested inside an AND
    "SELECT SUM(ord_hdr.tot_amt) AS m FROM ord_hdr "
    "WHERE ((sts_cd <> 'X') AND (ord_dt >= '2024-01-01'))",
])
def test_parenthesised_required_filter_satisfies(doc, sql):
    """A required filter in brackets still satisfies the rule.

    compile_metric parenthesises the filters it applies, so without this the
    linter reported the compiler's own output as missing the filter it had just
    added -- and the MCP server tells agents to check_sql before executing.
    """
    r = lint_sql(doc, sql)
    assert r["ok"] and not r["findings"], render_findings(r)


def test_parenthesised_but_wrong_filter_is_still_flagged(doc):
    """Unwrapping brackets must not make the check credulous."""
    r = lint_sql(doc, "SELECT SUM(ord_hdr.tot_amt) AS m FROM ord_hdr WHERE (sts_cd <> 'P')")
    assert _rules(r) == {"missing_required_filter"}


def test_inherited_filter_missing_on_child_fact(doc):
    r = lint_sql(doc, "SELECT p.dept_cd, sum(l.line_amt) FROM ord_ln l "
                      "JOIN prod_ref p ON l.prod_id = p.prod_id GROUP BY 1")
    assert _rules(r) == {"missing_required_filter"} and r["findings"][0]["table"] == "ord_ln"


# ------------------------------------------------------------ each rule

def test_unknown_column(doc):
    r = lint_sql(doc, "SELECT SUM(tot_sls_amt) FROM dly_sls_agg JOIN date_dim "
                      "ON dly_sls_agg.agg_dt_key = date_dim.date_key WHERE date_dim.date_key = "
                      "(SELECT date_key FROM date_dim WHERE date_value = '2024-06-15')")
    assert not r["ok"]
    assert [f["column"] for f in r["findings"]] == ["date_value"]  # reported once


def test_correlated_reference_is_flagged(doc):
    # ord_rtn has no ord_id: DuckDB resolves it to the OUTER ord_hdr.ord_id and the
    # IN (...) becomes vacuously true — silently wrong, no execution error.
    r = lint_sql(doc, "SELECT round(sum(oh.tot_amt), 2) FROM ord_hdr oh WHERE oh.sts_cd <> 'X' "
                      "AND oh.ord_id IN (SELECT DISTINCT ord_id FROM ord_rtn)")
    assert _rules(r) == {"correlated_reference"}
    f = r["findings"][0]
    assert f["table"] == "ord_hdr" and f["column"] == "ord_id" and "outer" in f["message"]


def test_deprecated_table_names_replacement(doc):
    r = lint_sql(doc, "SELECT SUM(amount) FROM ord_hdr_legacy WHERE status <> 'CANCELLED'")
    dep = [f for f in r["findings"] if f["rule"] == "deprecated_table"]
    assert dep and "ord_hdr" in dep[0]["fix"]


def test_missing_required_filter_measure_scope(doc):
    r = lint_sql(doc, "SELECT SUM(tot_amt) AS total_order_revenue FROM ord_hdr")
    assert _rules(r) == {"missing_required_filter"}
    assert r["findings"][0]["severity"] == "error"
    assert "sts_cd <> 'X'" in r["findings"][0]["fix"]


def test_required_filter_touched_but_different_is_warning(doc):
    r = lint_sql(doc, "SELECT SUM(tot_amt) FROM ord_hdr WHERE sts_cd = 'C'")
    f = r["findings"][0]
    assert f["rule"] == "missing_required_filter" and f["severity"] == "warning"


def test_fanout_aggregate(doc):
    r = lint_sql(doc, "SELECT d.dept_nm, SUM(oh.tot_amt) FROM ord_hdr oh "
                      "JOIN ord_ln ol ON oh.ord_id = ol.ord_id "
                      "JOIN prod_ref pr ON ol.prod_id = pr.prod_id "
                      "JOIN dept_dim d ON pr.dept_cd = d.dept_cd "
                      "WHERE oh.sts_cd <> 'X' GROUP BY 1")
    assert _rules(r) == {"fanout_aggregate"}
    f = r["findings"][0]
    assert f["table"] == "ord_hdr" and "ord_ln" in f["message"] and "EXISTS" in f["fix"]


def test_scd2_without_validity_is_warning(doc):
    r = lint_sql(doc, "SELECT cm.seg_cd, SUM(o.tot_amt) FROM ord_hdr o JOIN cust_mstr cm "
                      "ON o.cust_id = cm.cust_id WHERE o.sts_cd <> 'X' GROUP BY 1")
    assert r["ok"] and _rules(r) == {"scd2_without_validity"}
    assert "eff_start_dt" in r["findings"][0]["fix"]


def test_parse_error(doc):
    r = lint_sql(doc, "SELEC tot_amt FRM ord_hdr")
    assert not r["ok"] and _rules(r) == {"parse_error"}


def test_unknown_table(doc):
    r = lint_sql(doc, "SELECT count(*) FROM orders_final")
    assert _rules(r) == {"unknown_table"}


# A spreadsheet export names columns "Applied Status" and "Req / Job ID".
# Written bare they do not parse, and the raw sqlglot message points at the
# second word, so the hint carries the whole fix.
SPACED = {"semantic_layer": {"tables": [
    {"name": "t", "columns": [{"name": "Applied Status"}, {"name": "Company"}]}]}}


@pytest.mark.parametrize("dialect,quote", [
    ("duckdb", '"'), ("postgres", '"'), ("snowflake", '"'), ("bigquery", "`")])
def test_parse_error_names_the_dialects_own_quote_character(dialect, quote):
    """BigQuery quotes with a backtick; the other three with a double quote.

    Telling a BigQuery user to write "my column" is wrong twice over -- there
    a backtick is correct and a double-quoted name is a string literal -- so
    a single hard-coded quote character would send the model round the loop
    this hint exists to end.
    """
    r = lint_sql(SPACED, "SELECT Company FROM t WHERE Applied Status IS NOT NULL",
                 dialect=dialect)
    assert not r["ok"] and _rules(r) == {"parse_error"}
    fix = r["findings"][0]["fix"]
    assert f"{quote}Applied Status{quote}" in fix
    assert ("backticks" if quote == "`" else "double quotes") in fix


def test_bigquery_backticks_are_not_called_a_mysql_mistake():
    """The same SQL is correct in BigQuery, so it must lint clean there."""
    sql = "SELECT `Applied Status` FROM t"
    assert lint_sql(SPACED, sql, dialect="bigquery")["ok"]
    r = lint_sql(SPACED, sql, dialect="duckdb")
    assert not r["ok"]
    assert "double quotes" in r["findings"][0]["fix"]


def test_run_carries_the_quoting_hint_on_a_parse_refusal():
    """The hint must reach `agent_query.run`, not only `check_sql`.

    `run` refuses unparseable SQL in `select_only`, which executes BEFORE the
    linter, so a hint attached only to `parse_error` never reached an agent's
    repair round -- the exact failure a real user reported, whose error text
    ("this does not parse as duckdb SQL") is select_only's wording and not
    lint_sql's. Caught by browser/test/slice6.mjs driving the real ask loop;
    lint_sql's own tests could not see it, because lint_sql is not on it.
    """
    from semlayer.agent_query import select_only
    from semlayer.lint import quoting_hint

    sql = "SELECT DISTINCT Company FROM t WHERE Applied Status <> ''"
    refused = select_only(sql)
    assert refused is not None and "does not parse" in refused
    assert "double quotes" not in refused          # the raw message says nothing
    hint = quoting_hint(SPACED, sql)
    assert hint and '"Applied Status"' in hint     # the hint does


# A price per unit sums to nothing meaningful. The layer records that by
# leaving `sum` out of `allowed`; these pin that the linter SAYS it, because a
# fact recorded and never surfaced is one nobody acts on.
RATES = {"semantic_layer": {"tables": [{
    "name": "lines", "columns": [
        {"name": "unit_price", "entity_role": "measure", "semantic_type": "monetary_value",
         "aggregations": {"allowed": ["avg", "min", "max"], "default": "avg"}},
        {"name": "line_amount", "entity_role": "measure", "semantic_type": "monetary_value",
         "aggregations": {"allowed": ["sum", "avg", "min", "max", "count"], "default": "sum"}},
        {"name": "quantity", "entity_role": "measure", "semantic_type": "quantity",
         "aggregations": {"allowed": ["sum", "avg", "min", "max", "count"], "default": "sum"}},
        {"name": "line_no", "entity_role": "measure", "semantic_type": "quantity",
         "aggregations": {"allowed": ["sum", "avg", "min", "max", "count"], "default": "sum"}},
    ]}]}}


def test_summing_a_rate_is_refused_with_the_arithmetic_that_would_be_right():
    r = lint_sql(RATES, "SELECT SUM(unit_price) AS total_unit_price FROM lines")
    assert _rules(r) == {"non_additive_aggregate"}
    f = r["findings"][0]
    assert "rate per unit" in f["message"] and "avg, min, max" in f["message"]
    # the weighted average, not avg(unit_price), which is its own trap
    assert "SUM(lines.line_amount) / SUM(lines.quantity)" in f["fix"]


def test_the_weighted_average_hint_does_not_divide_by_an_ordinal():
    """`line_no` profiles as a quantity and is the first such column here.

    The naive pick produced "SUM(line_amount) / SUM(line_no)" -- wrong
    arithmetic inside a sentence correcting someone else's arithmetic.
    """
    f = lint_sql(RATES, "SELECT SUM(unit_price) FROM lines")["findings"][0]
    assert "line_no" not in f["fix"]


def test_correct_arithmetic_over_a_rate_still_passes():
    """A rate times a count IS an amount; only a bare column under SUM is wrong."""
    for sql in ("SELECT SUM(line_amount) FROM lines",
                "SELECT SUM(quantity * unit_price) FROM lines",
                "SELECT AVG(unit_price) FROM lines",
                "SELECT MIN(unit_price), MAX(unit_price) FROM lines",
                "SELECT SUM(line_amount) / SUM(quantity) FROM lines"):
        assert lint_sql(RATES, sql)["ok"], sql


def test_rate_columns_are_classified_as_the_golds_say():
    """The rule is fitted to the hand-authored golds, so it is pinned to them.

    `tpcds_clean` draws the line this test is really about: `cs_list_price` is
    a unit price and `cs_ext_list_price` is price x quantity, so an amount
    marker must beat a rate token. `wholesale_cost` stays additive because bare
    "cost" is not a rate -- only the unit pair is.
    """
    from semlayer.profile.run import non_additive

    for name in ("unit_price", "unit_cost", "list_price", "to_usd_rate", "disc_pct",
                 "cs_list_price", "cs_sales_price", "i_current_price", "prod_unit_cost",
                 "discount_pct", "tip_rate", "category_pct_of_month_volume",
                 "revenue_per_order"):
        assert non_additive(name), f"{name} should be non-additive"
    for name in ("cs_ext_list_price", "cs_ext_sales_price", "cs_ext_wholesale_cost",
                 "cs_wholesale_cost", "cr_return_ship_cost", "cs_ext_ship_cost",
                 "line_amount", "tot_amt", "quantity", "qty", "order_total",
                 "total_price", "person_count"):
        assert not non_additive(name), f"{name} should be additive"


def test_no_terminal_escapes_reach_a_model_or_a_browser():
    """sqlglot underlines the bad token with ANSI escapes; they must not ship.

    `ParseError` text carries \x1b[4m ... \x1b[0m around one word. That is a
    terminal's idea of emphasis. The same string is handed to a model over MCP
    and rendered in a browser tab, where it reads as "Applied [4mStatus[0m" --
    the reader is shown corruption at the moment they are told what is wrong.
    Truncation could also cut mid-sequence and leave a dangling escape.
    """
    import re

    from semlayer.agent_query import select_only

    esc = re.compile(r"\x1b\[")
    sqls = ["SELECT Company FROM t WHERE Applied Status <> ''",
            "SELECT count(*) FROM t WHERE `Applied Status` IS NOT NULL"]
    for sql in sqls:
        refused = select_only(sql)
        assert refused is not None
        assert not esc.search(refused), f"escape reached select_only: {refused!r}"
        finding = lint_sql(SPACED, sql)["findings"][0]
        assert not esc.search(finding["message"]), f"escape reached lint: {finding!r}"
        # and the message is still useful once the escapes are gone
        assert "Unexpected token" in refused or "Expecting" in refused


def test_plain_sql_error_truncates_after_stripping_not_before():
    """The limit must count characters a reader sees, not escape bytes."""
    from semlayer.errors import plain_sql_error

    class Fake(Exception):
        pass

    e = Fake("\x1b[4m" + "x" * 50 + "\x1b[0m")
    out = plain_sql_error(e, 20)
    assert out == "x" * 20              # 20 real characters, not 20 bytes of escape
    assert "\x1b" not in out


def test_quoting_hint_on_a_malformed_document_is_none_not_a_crash():
    from semlayer.lint import quoting_hint
    assert quoting_hint({}, "SELECT 1") is None


def test_unqualified_unknown_column_lists_the_columns():
    """Without this a model spends a second draft discovering what IS there."""
    r = lint_sql(SPACED, "SELECT nope FROM t")
    assert _rules(r) == {"unknown_column"}
    assert "Applied Status" in r["findings"][0]["fix"]


# ------------------------------------------------------------ surfaces

def test_render_findings_carries_fix_hints(doc):
    text = render_findings(lint_sql(doc, "SELECT SUM(tot_amt) FROM ord_hdr"))
    assert "[error] missing_required_filter" in text and "fix:" in text


def test_mcp_check_sql_tool_is_registered(doc):
    pytest.importorskip("mcp")
    srv = mcp_server.build_server(doc)
    import asyncio
    tools = asyncio.run(srv.list_tools())
    assert "check_sql" in {t.name for t in tools}


def test_unknown_dialect_is_a_finding_not_an_exception(doc):
    """An agent that guesses the dialect must get a fix hint, not a stack trace.

    Found by examples/agent_pipeline: a model called check_sql with
    dialect="sql", sqlglot raised, the error reached the agent as opaque text,
    and it retried with "tsql" -- linting DuckDB SQL as T-SQL.
    """
    r = lint_sql(doc, "SELECT 1", dialect="sql")
    assert r["ok"] is False
    assert _rules(r) == {"unknown_dialect"}
    assert "duckdb" in r["findings"][0]["fix"]
