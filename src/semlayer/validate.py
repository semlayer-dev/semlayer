# SPDX-License-Identifier: FSL-1.1-ALv2
"""Two-stage validation for semantic layer documents.

Stage 1: JSON Schema validation against the spec version declared in the document.
Stage 2: reference resolution — every table/column/hierarchy/metric reference must
resolve within the document (SPEC.md §4), plus contract lints the schema can't express.

An annotations document (SPEC.md §2.15) goes through the same two stages against
its own schema and the layer it names. `validate_any` picks by top-level key.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

import jsonschema
import yaml

# packaged copy (works in installed wheels); the repo-root spec/ is the
# public-facing canonical source — a test asserts the two never drift
_SPEC_DIR = Path(__file__).resolve().parent / "spec"


@dataclass
class ValidationResult:
    """Accumulated errors/warnings from validating one semantic layer document."""

    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """A document is valid iff it produced no errors (warnings are non-blocking)."""
        return not self.errors


def _load_schema(name: str = "semantic-layer") -> dict:
    """Load one of the current spec version's JSON Schemas from disk."""
    with open(_SPEC_DIR / f"{name}.schema.json") as f:
        return json.load(f)


# PyYAML's pure-Python SafeLoader parsed a 6 MB layer (2,000 tables) in
# 44 s; the C loader, same grammar and same result, in 7 s. Every command
# that opens a layer went through the slow one, so a 42 MB layer (15,000
# tables) took about five minutes to open. The C extension ships in the
# PyYAML wheels for every platform we run on; the fallback is for a source
# build without libyaml.
_SAFE_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def load_yaml(text: str) -> dict:
    """yaml.safe_load, with the C loader when PyYAML has one."""
    return yaml.load(text, Loader=_SAFE_LOADER)  # a safe loader, C-accelerated


def load_document(path: str | Path) -> dict:
    """Parse a semantic layer YAML document into a plain dict."""
    return load_yaml(Path(path).read_text())


@dataclass
class _Ctx:
    """Reference indexes + the result collector, shared by all per-section checks.

    Built once per document so each check function stays a flat loop over its own
    section instead of re-deriving tables/columns/hierarchies/metrics locally.
    """

    sl: dict
    tables: dict
    columns: dict
    hierarchies: dict
    metrics: dict
    result: ValidationResult

    def check_table(self, ref: str, ctx: str) -> None:
        """Record an error if `ref` is not a declared table name."""
        if ref not in self.tables:
            self.result.errors.append(f"ref: {ctx}: unknown table '{ref}'")

    def check_column(self, ref: str, ctx: str) -> None:
        """Record an error if `ref` is not a declared 'table.column' reference."""
        if ref not in self.columns:
            self.result.errors.append(
                f"ref: {ctx}: unknown column reference '{ref}' (expected 'table.column')"
            )

    def check_dimension(self, ref: str, ctx: str) -> None:
        """A metric dimension: 'table.column', 'hierarchy.level', or 'hierarchy.*'."""
        if ref in self.columns:
            return
        head, _, tail = ref.partition(".")
        if head in self.hierarchies:
            h = self.hierarchies[head]
            if tail == "*":
                return
            level_names = {lv["name"] for lv in h.get("levels", [])}
            aliases = set(h.get("level_aliases", {}))
            if tail in level_names or tail in aliases:
                return
            self.result.errors.append(
                f"ref: {ctx}: '{tail}' is not a declared level of hierarchy '{head}' "
                f"(closed vocabulary; declared: {sorted(level_names)})"
            )
            return
        self.result.errors.append(
            f"ref: {ctx}: '{ref}' resolves to neither a column nor a hierarchy level"
        )

    def check_any_ref(self, ref: str, ctx: str) -> None:
        """A deprecation replacement may target any table/column/metric/hierarchy."""
        known = (
            self.tables.keys() | self.columns.keys()
            | self.metrics.keys() | self.hierarchies.keys()
        )
        if ref in known:
            return
        self.result.errors.append(f"ref: {ctx}: deprecation replacement '{ref}' does not resolve")


def _check_foreign_keys(c: _Ctx) -> None:
    for cref, col in c.columns.items():
        fk = col.get("foreign_key")
        if fk:
            c.check_column(fk["references"], f"column {cref} foreign_key")


def _check_relationships(c: _Ctx) -> None:
    for rel in c.sl.get("relationships", []):
        if rel.get("lifecycle") == "orphaned":
            continue        # an end that no longer exists is what orphaned records (SPEC.md)
        for side in ("from", "to"):
            tref = rel[side]["table"]
            c.check_table(tref, f"relationship {rel.get('name')} {side}")
            if tref in c.tables:
                for col in rel[side]["columns"]:
                    c.check_column(f"{tref}.{col}", f"relationship {rel.get('name')} {side}")


def _check_hierarchies(c: _Ctx) -> None:
    for hname, h in c.hierarchies.items():
        dt = h.get("dimension_table")
        if dt:
            c.check_table(dt, f"hierarchy {hname}")
        for lv in h.get("levels", []):
            col = lv.get("column")
            if col and dt and dt in c.tables:
                c.check_column(f"{dt}.{col}", f"hierarchy {hname} level {lv['name']}")
        for alias, target in h.get("level_aliases", {}).items():
            if target not in {lv["name"] for lv in h.get("levels", [])}:
                c.result.errors.append(
                    f"ref: hierarchy {hname}: alias '{alias}' targets unknown level '{target}'"
                )
        if h.get("kind") == "time" and not h.get("base_column"):
            c.result.warnings.append(f"hierarchy {hname}: time hierarchy without base_column")


def _check_aggregates(c: _Ctx) -> None:
    for agg in c.sl.get("aggregate_tables", []):
        c.check_table(agg["table"], f"aggregate_table {agg['table']}")
        c.check_table(agg["aggregates"], f"aggregate_table {agg['table']} base")
        is_heuristic = agg.get("mapping_source") == "heuristic"
        is_verified = agg.get("routing", {}).get("status") == "verified"
        if is_heuristic and is_verified:
            c.result.errors.append(
                f"contract: aggregate_table {agg['table']}: heuristic mappings cannot have "
                f"verified routing (SPEC.md §2.7)"
            )


def _check_simple_metric(c: _Ctx, mname: str, m: dict) -> None:
    if not m.get("measure"):
        c.result.errors.append(f"metric {mname}: simple metric requires 'measure'")
        return
    c.check_column(m["measure"], f"metric {mname} measure")
    col = c.columns.get(m["measure"])
    if col is not None and "aggregations" not in col:
        c.result.errors.append(
            f"contract: metric {mname}: measure '{m['measure']}' has no aggregations "
            f"block (metrics may only reference modeled measures)"
        )


def _check_ratio_metric(c: _Ctx, mname: str, m: dict) -> None:
    for part in ("numerator", "denominator"):
        if not m.get(part):
            c.result.errors.append(f"metric {mname}: ratio metric requires '{part}'")
        elif m[part] not in c.metrics and m[part] not in c.columns:
            c.result.errors.append(
                f"ref: metric {mname}: {part} '{m[part]}' is neither a declared metric "
                f"nor a modeled 'table.column' measure"
            )


def _check_derived_metric(c: _Ctx, mname: str, m: dict) -> None:
    for im in m.get("input_metrics", []):
        if im not in c.metrics:
            c.result.errors.append(f"ref: metric {mname}: input metric '{im}' is not declared")


_METRIC_CHECKS = {
    "simple": _check_simple_metric,
    "ratio": _check_ratio_metric,
    "derived": _check_derived_metric,
}


def _check_metrics(c: _Ctx) -> None:
    for mname, m in c.metrics.items():
        check = _METRIC_CHECKS.get(m["type"])
        if check is not None:
            check(c, mname, m)
        for d in m.get("dimensions", []):
            c.check_dimension(d, f"metric {mname} dimension")


def _check_deprecations(c: _Ctx) -> None:
    for tname, t in c.tables.items():
        if t.get("lifecycle") == "deprecated" and t.get("deprecation", {}).get("replacement"):
            c.check_any_ref(t["deprecation"]["replacement"], f"table {tname}")
        for col in t.get("columns", []):
            replacement = col.get("deprecation", {}).get("replacement")
            if col.get("lifecycle") == "deprecated" and replacement:
                c.check_any_ref(replacement, f"column {tname}.{col['name']}")
            # contract: metric filters cannot cite llm_guess-only enum decodes — checked at
            # compile time; here we lint that guessed decodes exist alongside a warning.
            for ev in col.get("enum_values", []) or []:
                if ev.get("decode_source") == "llm_guess":
                    c.result.warnings.append(
                        f"column {tname}.{col['name']}: enum value '{ev['value']}' decode is an "
                        f"LLM guess — review-gated; metric filters may not reference it "
                        f"(SPEC.md §2.8)"
                    )


def _check_repo_knowledge(c: _Ctx) -> None:
    rk = c.sl.get("repo_knowledge", {})
    for entry in rk.get("routing", []):
        for tref in entry.get("use", []):
            c.check_table(tref, f"routing intent '{entry['intent']}' use")
        for av in entry.get("avoid", []):
            c.check_table(av["table"], f"routing intent '{entry['intent']}' avoid")
    for dom in rk.get("domains", []):
        for tref in dom.get("tables", []):
            c.check_table(tref, f"domain '{dom['name']}'")


def proposal_id(kind: str, target: str, value: dict) -> str:
    """The id a proposal must carry: a hash of what it claims, not of who or when.

    The same claim made again, by anyone, gets the same id, which is how a
    claim already rejected is recognised instead of being queued twice.
    """
    claim = f"{kind}|{target}|{json.dumps(value, sort_keys=True)}"
    return "p-" + hashlib.sha1(claim.encode(), usedforsecurity=False).hexdigest()[:8]


def _closed(required: dict, optional: dict | None = None) -> dict:
    return {"type": "object", "required": list(required), "additionalProperties": False,
            "properties": {**required, **(optional or {})}}


# What `value` holds for each proposal kind: the spec's own shape for the
# field it would write. Checked here rather than as a `oneOf` in the schema,
# whose errors would list every kind's complaint instead of the one that
# matters. `$ref`s resolve against the layer schema's `$defs`.
_STRING = {"type": "string", "minLength": 1}
_PROPOSAL_VALUES: dict[str, dict] = {
    "required_filter": {"$ref": "#/$defs/required_filter"},
    "deprecation": _closed({"replacement": _STRING}, {"reason": {"type": "string"}}),
    "foreign_key": {"$ref": "#/$defs/column/properties/foreign_key"},
    "column_type": _closed({"semantic_type": {"$ref": "#/$defs/semantic_type"},
                            "entity_role": {"$ref": "#/$defs/entity_role"}}),
    "table_type": _closed({"table_type": {"$ref": "#/$defs/table/properties/table_type"}}),
    "metric": {"$ref": "#/$defs/metric"},
    "description": _closed({"text": _STRING}),
    "routing_avoid": _closed({"intent": _STRING, "table": _STRING, "reason": _STRING}),
    "enum_decode": _closed(
        {"value": {"$ref": "#/$defs/enum_value/properties/value"}, "meaning": _STRING},
        {"decode_source": {"$ref": "#/$defs/enum_value/properties/decode_source"}}),
}

# which level of object each kind may target; `metric` names a new one
_PROPOSAL_TARGETS: dict[str, tuple[str, ...]] = {
    "required_filter": ("table",),
    "deprecation": ("table", "column", "metric"),
    "foreign_key": ("column",),
    "column_type": ("column",),
    "table_type": ("table",),
    "description": ("table", "column", "metric"),
    "routing_avoid": ("table",),
    "enum_decode": ("column",),
}
_METRIC_PREFIX = "metrics/"


def _level_of(c: _Ctx, ref: str) -> str | None:
    """Whether `ref` names a table, a column or a metric (`metrics/<name>`); None when nothing."""
    # a hub file names its own objects bare; resolved, they carry its name
    prefixes = ("", f"{c.sl['name']}/") if c.sl.get("members") else ("",)
    # tables first: a hub may have a member called `metrics`
    if any(p + ref in c.tables for p in prefixes):
        return "table"
    if any(p + ref in c.columns for p in prefixes):
        return "column"
    name = ref.removeprefix(_METRIC_PREFIX)
    known = name != ref and any(p + name in c.metrics for p in prefixes)
    return "metric" if known else None


def _check_proposal_values(proposals: list[dict], result: ValidationResult) -> None:
    """What a proposal can be checked for on its own: value shape, id, no duplicates."""
    if not proposals:
        return
    defs = _load_schema()["$defs"]
    seen: set[str] = set()
    for p in proposals:
        pid, kind, value = p["id"], p["kind"], p["value"]
        if pid in seen:
            result.errors.append(f"proposal {pid}: duplicate id")
        seen.add(pid)
        shape = jsonschema.Draft202012Validator({**_PROPOSAL_VALUES[kind], "$defs": defs})
        bad = [f"proposal {pid} ({kind}): value"
               f"{''.join(f'/{x}' for x in err.absolute_path)}: {err.message}"
               for err in shape.iter_errors(value)]
        result.errors.extend(bad)
        if bad:
            continue        # a value of the wrong shape may not even serialise
        if kind == "metric" and p["target"] != _METRIC_PREFIX + value["name"]:
            result.errors.append(f"proposal {pid} (metric): target '{p['target']}' must be "
                                 f"'{_METRIC_PREFIX}{value['name']}', the metric it defines")
        if kind == "routing_avoid" and p["target"] != value["table"]:
            result.errors.append(f"proposal {pid} (routing_avoid): target '{p['target']}' and "
                                 f"value.table '{value['table']}' must be the same table")
        want = proposal_id(kind, p["target"], value)
        if pid != want:
            result.errors.append(f"proposal {pid} ({kind}): id does not match its content "
                                 f"(expected {want})")


def _check_proposal_refs(c: _Ctx, proposals: list[dict], in_layer: bool) -> None:
    """Resolve what each proposal names against the layer in `c`.

    In the layer itself a dangling reference is an error, as everywhere in
    SPEC.md §4. In an annotations document it is a warning: the base may have
    moved on since, and the row is kept and skipped.
    """
    def missing(ctx: str, ref: str) -> None:
        if in_layer:
            c.result.errors.append(f"ref: {ctx}: '{ref}' does not resolve")
        else:
            _base_missing(c.result, ref)

    for p in proposals:
        ctx, target = f"proposal {p['id']} ({p['kind']})", p["target"]
        level = _level_of(c, target)
        if p["kind"] == "metric":
            if level and p["status"] == "pending":
                (c.result.errors if in_layer else c.result.warnings).append(
                    f"{ctx}: '{target}' already exists; a pending metric proposal names a new one")
            continue
        allowed = _PROPOSAL_TARGETS[p["kind"]]
        if level is None:
            missing(f"{ctx} target", target)
        elif level not in allowed:
            c.result.errors.append(f"{ctx}: target must be a {' or '.join(allowed)}; "
                                   f"'{target}' is a {level}")
        references = p["value"].get("references")
        if p["kind"] == "foreign_key" and references is not None \
                and _level_of(c, references) != "column":
            missing(f"{ctx} references (expected 'table.column')", references)


def _check_proposals(c: _Ctx) -> None:
    proposals = c.sl.get("proposals", [])
    _check_proposal_values(proposals, c.result)
    _check_proposal_refs(c, proposals, in_layer=True)


def _schema_errors(doc: dict, schema: dict) -> list[str]:
    """Stage 1 findings, in document order, each with the path it was found at."""
    found = jsonschema.Draft202012Validator(schema).iter_errors(doc)
    return [f"schema: {'/'.join(str(p) for p in err.absolute_path) or '<root>'}: {err.message}"
            for err in sorted(found, key=lambda e: list(e.absolute_path))]


def _index(sl: dict, result: ValidationResult) -> _Ctx:
    """The reference indexes of one document body."""
    tables = {t["name"]: t for t in sl.get("tables", [])}
    columns = {
        f"{tname}.{col['name']}": col
        for tname, t in tables.items()
        for col in t.get("columns", [])
    }
    hierarchies = {h["name"]: h for h in sl.get("hierarchies", [])}
    metrics = {m["name"]: m for m in sl.get("metrics", [])}
    return _Ctx(
        sl=sl, tables=tables, columns=columns,
        hierarchies=hierarchies, metrics=metrics, result=result,
    )


def validate_document(doc: dict) -> ValidationResult:
    """Validate a parsed semantic layer document against schema + reference contracts."""
    result = ValidationResult(errors=_schema_errors(doc, _load_schema()))
    if result.errors:
        return result  # reference checks assume a structurally valid doc

    c = _index(doc["semantic_layer"], result)

    _check_foreign_keys(c)
    _check_relationships(c)
    _check_hierarchies(c)
    _check_aggregates(c)
    _check_metrics(c)
    _check_deprecations(c)
    _check_repo_knowledge(c)
    _check_proposals(c)

    return result


def present(sl: dict) -> dict:
    """The layer's body without what the warehouse no longer has.

    An orphaned object stays in the layer as a record. To annotations written
    about it, it is as missing as one that was never there.
    """
    def kept(objs: list[dict] | None) -> list[dict]:
        return [o for o in objs or [] if o.get("lifecycle") != "orphaned"]

    return {**sl, "metrics": kept(sl.get("metrics")),
            "tables": [{**t, "columns": kept(t.get("columns"))} for t in kept(sl.get("tables"))]}


def _base_missing(result: ValidationResult, ref: str) -> None:
    """Record, once, a reference the base no longer (or does not yet) have."""
    warning = f"base_missing: {ref}"
    if warning not in result.warnings:
        result.warnings.append(warning)


def _check_base(sa: dict, base_sl: dict, result: ValidationResult) -> None:
    """The document must be about this base: same name, and same warehouse if it says one."""
    want, have = sa["base"], base_sl.get("name")
    if want["name"] != have:
        result.errors.append(f"base: annotations are for layer '{want['name']}', "
                             f"but the base is named '{have}'")
    warehouse, base_warehouse = want.get("warehouse"), base_sl.get("warehouse")
    if warehouse and not base_warehouse:
        result.warnings.append(f"base: annotations name warehouse '{warehouse}'; "
                               f"the base does not record one, so it was not compared")
    elif warehouse and warehouse != base_warehouse:
        result.errors.append(f"base: annotations are for warehouse '{warehouse}', "
                             f"but the base describes '{base_warehouse}'")


def _check_annotation_refs(sa: dict, c: _Ctx) -> None:
    """Warn about every row whose object the base does not have."""
    refs: list[str] = []
    for t in sa.get("tables", []):
        refs.append(t["ref"])
        if t["ref"] in c.tables:        # one warning for a missing table, not one per column
            refs.extend(f"{t['ref']}.{col['ref']}" for col in t.get("columns", []))
    for entry in sa.get("routing", []):
        refs.extend(entry["use"])
    for ref in refs:
        if _level_of(c, ref) is None:
            _base_missing(c.result, ref)
    for m in sa.get("metrics", []):
        if _level_of(c, _METRIC_PREFIX + m["ref"]) is None:
            _base_missing(c.result, m["ref"])


def validate_annotations(doc: dict, base: dict | None = None) -> ValidationResult:
    """Validate a parsed annotations document, and against its base layer when given.

    `base` is a layer document; for a hub, pass the resolved set
    (`setdoc.load_set(path).doc`), where refs are `member/table`. Without a
    base only the document itself is checked.
    """
    result = ValidationResult(errors=_schema_errors(doc, _load_schema("semantic-annotations")))
    if result.errors:
        return result
    sa = doc["semantic_annotations"]
    proposals = sa.get("proposals", [])
    _check_proposal_values(proposals, result)
    if base is None:
        return result
    base_sl = base["semantic_layer"]
    _check_base(sa, base_sl, result)
    if base_sl.get("name") != sa["base"]["name"]:
        return result       # someone else's layer: every ref would be reported missing
    c = _index(present(base_sl), result)
    _check_annotation_refs(sa, c)
    _check_proposal_refs(c, proposals, in_layer=False)
    return result


def _validate_hub(path: str | Path) -> ValidationResult:
    """Resolve the hub with its members and validate the set."""
    from semlayer.setdoc import SetError, load_set, set_checks
    try:
        rs = load_set(path)
    except SetError as e:
        r = ValidationResult()
        r.errors.append(f"set: {e}")
        return r
    result = validate_document(rs.doc)
    result.errors.extend(set_checks(rs))
    return result


def _read_mapping(path: str | Path) -> tuple[dict, str | None]:
    """The document at `path`, or an empty one and why it could not be read."""
    try:
        doc = load_document(path)
    except yaml.YAMLError as e:
        return {}, f"yaml: {e}"
    except FileNotFoundError:
        # Reported, not raised: `validate` takes several paths and should
        # say which one is missing and carry on, the same as it does for a
        # file that parses but fails. Previously this escaped as a
        # traceback, so a mistyped filename looked like a crash.
        return {}, f"file not found: {path}"
    except IsADirectoryError:
        return {}, f"not a file: {path}"
    except PermissionError:
        return {}, f"cannot read: {path}"
    if not isinstance(doc, dict):
        return {}, "document is not a mapping"
    return doc, None


def validate_file(path: str | Path) -> ValidationResult:
    """Load and validate a document from a YAML file path; a hub is validated as a set.

    A hub (a document with `members`) is resolved with its members into one
    document first, so cross-member references are checked, then the set's
    own rules are applied (names, shared sources, warehouses). A member on
    its own validates as any document does: it knows nothing of the set.
    """
    from semlayer.setdoc import is_hub
    doc, problem = _read_mapping(path)
    if problem:
        return ValidationResult(errors=[problem])
    return _validate_hub(path) if is_hub(doc) else validate_document(doc)


def _load_base(path: str | Path) -> tuple[dict, str | None]:
    """The layer at `path`, a hub resolved with its members, or why it cannot be a base."""
    from semlayer.setdoc import SetError, load_set
    doc, problem = _read_mapping(path)
    if problem:
        return {}, f"base: {problem}"
    if not isinstance(doc.get("semantic_layer"), dict):
        return {}, f"base: {path} is not a semantic layer document"
    try:
        return load_set(path).doc, None
    except SetError as e:
        return {}, f"base: {e}"


def validate_any(path: str | Path, base_path: str | Path | None = None) -> ValidationResult:
    """Validate a layer or an annotations document, told apart by its top-level key.

    `base_path` is the layer an annotations document is checked against. It is
    ignored for a layer, so one command line can name both kinds of file.
    """
    doc, problem = _read_mapping(path)
    if problem:
        return ValidationResult(errors=[problem])
    if "semantic_annotations" not in doc:
        return validate_file(path)
    if base_path is None:
        return validate_annotations(doc)
    base, problem = _load_base(base_path)
    if problem:
        return ValidationResult(errors=[problem])
    # A base that is itself broken cannot answer whether a ref resolves.
    broken = _schema_errors(base, _load_schema())
    if broken:
        return ValidationResult(errors=[f"base: {base_path} is not valid: {e}" for e in broken])
    return validate_annotations(doc, base)
