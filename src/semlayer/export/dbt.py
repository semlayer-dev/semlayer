# SPDX-License-Identifier: Apache-2.0
"""dbt semantic layer exporter (v1 target: dbt semantic_models + metrics YAML).

Lossy fields are REPORTED, never silently dropped (SPEC.md §5.6): confidence/
provenance/lifecycle, hierarchies, aggregate routing, and repo knowledge have
no dbt primitives — they land in the loss report and as `meta:` where safe.

A table's required filters go further than `meta:`. dbt does not act on meta,
so a rule left there is a rule nobody applies; the one place MetricFlow does
apply one is a metric's `filter`, and that is where they are composed.
"""

from __future__ import annotations

_AGG_MAP = {"sum": "sum", "avg": "average", "min": "min", "max": "max",
            "count": "count", "count_distinct": "count_distinct",
            "median": "median", "percentile": "percentile"}

# A `scope: measures` rule must not reach these (SPEC.md §2.2): it says which
# amounts count, not which rows exist.
_COUNT_AGGS = {"count", "count_distinct", "count_distinct_approx"}


def _export_column(c: dict, pk: set[str]) -> tuple[str, dict]:
    """Classify one column into a dbt entity/dimension/measure field.

    Returns (bucket, field) where bucket is "entity", "dimension", "measure",
    or "" for a column that maps to no dbt primitive.
    """
    role = c.get("entity_role")
    if c["name"] in pk:
        return "entity", {"name": c["name"], "type": "primary"}
    fk_types = {"foreign_key": "foreign", "unique_key": "unique", "natural_key": "natural"}
    fk_type = fk_types.get(role or "")
    if fk_type is not None:
        return "entity", {"name": c["name"], "type": fk_type}
    if c.get("semantic_type") in ("date", "timestamp_event", "timestamp_effective"):
        return "dimension", {"name": c["name"], "type": "time",
                             "type_params": {"time_granularity": "day"}}
    if role == "measure" and "aggregations" in c:
        agg = _AGG_MAP.get(c["aggregations"].get("default", "sum"), "sum")
        m = {"name": c["name"], "agg": agg}
        if c.get("description"):
            m["description"] = c["description"]
        return "measure", m
    if role in ("dimension", "metadata"):
        d = {"name": c["name"], "type": "categorical"}
        if c.get("description"):
            d["description"] = c["description"]
        return "dimension", d
    return "", {}


def _table_knowledge(t: dict) -> dict:
    """The knowledge a model carries in `meta.semlayer`; empty when the table has none."""
    k = t.get("knowledge") or {}
    out: dict = {}
    if k.get("usage_notes"):
        out["usage_notes"] = list(k["usage_notes"])
    if k.get("required_filters"):
        out["required_filters"] = [
            {key: f[key] for key in ("expr", "enforcement", "scope", "reason") if key in f}
            for f in k["required_filters"]]
    verified = [q for q in k.get("common_queries") or [] if q.get("verified")]
    if verified:
        out["verified_queries"] = [
            {key: q[key] for key in ("question", "sql", "verified_by") if key in q}
            for q in verified]
    return out


def _knowledge_losses(t: dict, losses: list[str]) -> None:
    """Record the parts of a table's knowledge dbt will not act on."""
    k, name = t.get("knowledge") or {}, t["name"]
    if any(f.get("enforcement") == "advisory" for f in k.get("required_filters") or []):
        losses.append(f"advisory filter on {name} has no dbt primitive; carried in meta only")
    if k.get("access_filters"):
        losses.append(f"access filters on {name} have no dbt primitive; not exported")
    queries = k.get("common_queries") or []
    if any(q.get("verified") for q in queries):
        losses.append(f"verified queries on {name}: not exported as saved_queries; "
                      "carried in meta only")
    if any(not q.get("verified") for q in queries):
        losses.append(f"unverified queries on {name} are advisory; not exported")


def _export_table(t: dict) -> dict:
    """Build one dbt semantic_models entry for an active (non-deprecated) table."""
    entities, dims, measures = [], [], []
    pk = set(t.get("primary_key") or [])
    for c in t["columns"]:
        bucket, field = _export_column(c, pk)
        if bucket == "entity":
            entities.append(field)
        elif bucket == "dimension":
            dims.append(field)
        elif bucket == "measure":
            measures.append(field)
    agg_time_dim = next((d["name"] for d in dims if d.get("type") == "time"), None)
    sm = {
        "name": t["name"],
        "model": f"ref('{t['name']}')",
        "description": t.get("description", ""),
        "defaults": {"agg_time_dimension": agg_time_dim},
        "entities": entities, "dimensions": dims, "measures": measures,
        "meta": {"semlayer": {"table_type": t.get("table_type"),
                              "lifecycle": t.get("lifecycle", "inferred"),
                              **_table_knowledge(t)}},
    }
    if sm["defaults"]["agg_time_dimension"] is None:
        del sm["defaults"]
    return sm


def _export_tables(sl: dict, losses: list[str]) -> list[dict]:
    """Export every non-deprecated, non-orphaned table; record the rest as losses."""
    semantic_models = []
    for t in sl["tables"]:
        if t.get("lifecycle") in ("deprecated", "orphaned"):
            losses.append(f"table {t['name']}: {t.get('lifecycle')} — not exported")
            continue
        semantic_models.append(_export_table(t))
        _knowledge_losses(t, losses)
    return semantic_models


def _sql_text(expr: str | dict, dialect: str, where: str, losses: list[str]) -> str:
    """One SQL string from a field that may be a per-dialect map."""
    if isinstance(expr, str):
        return expr
    if dialect in expr:
        return expr[dialect]
    used, sql = next(iter(expr.items()))
    losses.append(f"{where}: no {dialect or 'default'} form; exported the {used} one")
    return sql


def _is_count(m: dict, table: dict, column: str) -> bool:
    """Whether a simple metric counts rows. A ratio's numerator is always an amount."""
    if m.get("type") != "simple":
        return False
    agg = m.get("agg")
    if agg is None:
        col: dict = next((c for c in table["columns"] if c["name"] == column), {})
        agg = (col.get("aggregations") or {}).get("default")
    return agg in _COUNT_AGGS


def _required(table: dict) -> list[dict]:
    """The table's filters every consumer must apply."""
    return [f for f in (table.get("knowledge") or {}).get("required_filters") or []
            if f.get("enforcement") == "required"]


def _metric_filter(m: dict, tables: dict[str, dict], dialect: str,
                   losses: list[str]) -> str | dict | None:
    """The metric's own filter AND-ed with its base table's required filters.

    Inference already writes a discovered rule into the metrics it applies to,
    so a rule the metric states word for word is not added a second time. A
    ratio over two other metrics names no table: those metrics carry the rules.
    """
    own = m.get("filter")
    base, _, column = (m.get("measure") or m["numerator"]).partition(".")
    table = tables.get(base) if column else None
    rules = _required(table) if table else []
    if table and _is_count(m, table, column):
        rules = [f for f in rules if f.get("scope") != "measures"]
    if not rules:
        return own
    parts = [_sql_text(own, dialect, f"metric {m['name']} filter", losses)] if own else []
    for f in rules:
        sql = _sql_text(f["expr"], dialect, f"required filter on {base}", losses)
        if sql not in parts:
            parts.append(sql)
    return parts[0] if len(parts) == 1 else " AND ".join(f"({p})" for p in parts)


def _denominator_loss(m: dict, tables: dict[str, dict], losses: list[str]) -> None:
    """Report a ratio whose denominator lives on another table with rules of its own.

    A metric-level filter covers both sides, so the other table's rule cannot
    go there. The denominator is a count, which `scope: measures` never covers.
    """
    base = m["numerator"].split(".", 1)[0]
    other = m["denominator"].split(".", 1)[0]
    if "." in m["denominator"] and other != base and any(f.get("scope") != "measures"
                             for f in _required(tables.get(other) or {})):
        losses.append(f"metric {m['name']}: required filter on its denominator table "
                      f"{other} not composed")


def _export_metrics(sl: dict, losses: list[str]) -> list[dict]:
    """Export simple + ratio metrics (MetricFlow shapes); other types are losses."""
    metrics = []
    tables = {t["name"]: t for t in sl["tables"]}
    # `warehouse` is "<family>:<where>", and the family names are the dialect tags
    dialect = (sl.get("warehouse") or "").split(":", 1)[0]
    for m in sl.get("metrics", []):
        if m.get("type") == "simple":
            entry = {"name": m["name"], "type": "simple",
                     "label": m.get("display_name", m["name"]),
                     "type_params": {"measure": m["measure"].split(".", 1)[1]}}
        elif m.get("type") == "ratio":
            entry = {"name": m["name"], "type": "ratio",
                     "label": m.get("display_name", m["name"]),
                     "type_params": {
                         "numerator": m["numerator"].split(".", 1)[-1],
                         "denominator": m["denominator"].split(".", 1)[-1]}}
            _denominator_loss(m, tables, losses)
        else:
            losses.append(f"metric {m['name']}: type {m.get('type')} not exported "
                          "(exports simple + ratio)")
            continue
        composed = _metric_filter(m, tables, dialect, losses)
        if composed:
            entry["filter"] = composed
        metrics.append(entry)
    return metrics


def _collect_losses(sl: dict, losses: list[str]) -> None:
    """Record semlayer sections with no dbt primitive.

    SPEC.md §5.6: report, never drop silently.
    """
    sections = [
        ("hierarchies", "hierarchies"),
        ("aggregate_tables", "aggregate routing"),
        ("repo_knowledge", "repo knowledge"),
    ]
    for section, label in sections:
        if sl.get(section):
            losses.append(f"{label}: no dbt primitive — retained only in the semlayer document")
    losses.append("confidence/provenance: no dbt primitive — lifecycle carried in meta.semlayer")


def export_dbt(doc: dict) -> tuple[dict, list[str]]:
    """Export a semlayer document to dbt semantic_models + metrics YAML shapes."""
    sl = doc["semantic_layer"]
    losses: list[str] = []
    semantic_models = _export_tables(sl, losses)
    metrics = _export_metrics(sl, losses)
    _collect_losses(sl, losses)
    losses = list(dict.fromkeys(losses))   # one filter can fall back for many metrics
    return {"semantic_models": semantic_models, "metrics": metrics}, losses
