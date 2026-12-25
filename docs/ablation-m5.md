# M5 Ablation Report — the honest ontology gate

messy_mart re-measured 2026-12-24; fan_trap still carries its 2026-07-18
figures (that fixture is not in this harness, so this run did not touch it).
Answerer: Haiku + one error-repair round, contexts built through the same
MCP-surface functions agents use. Gold CQ suites (fixed, human-verified
expected answers, executed live). Cassette-pinned.

## Results (pass-rate)

| Fixture | schema_only | + semantic layer | + ontology base graph |
|---|---|---|---|
| messy_mart (38 CQs, messy warehouse) | 0.42 | **0.84** | 0.76 |
| fan_trap (8 CQs, small clean schema, measured 2026-07-18) | 0.88 | 0.88 | 0.88 |

Do not read the messy_mart row as a doubling of quality since July. The
0.34 / 0.45 / 0.45 it replaces had been stale for months: replaying the
cassettes committed on main, before any of the changes that prompted this
re-measurement, already produced 0.42 / 0.82 / 0.82. The engine improved
somewhere between those two recordings without this document following, which
is the same failure the numbers themselves describe -- a fact recorded and
never surfaced. The only movement attributable to the change that triggered
this run is 0.82 -> 0.84 on the semantic column and 0.82 -> 0.76 on the
ontology column.

## Findings

1. **The semantic layer materially lifts a messy warehouse: +42 points
   absolute (0.42 -> 0.84, double the raw-schema rate).** The single clearest
   case: "total revenue"
   under raw schema returns $16.3M (sums cancelled orders); with the
   discovered business rule it returns the correct $14.6M. Raw-schema
   errors of this class are SILENT — valid SQL, wrong number.
2. **The repair round only helps the semantic condition.** Raw-schema
   failures are semantically wrong but executable (unrepairable without
   meaning); semantic-layer residuals are loud mechanical errors that one
   repair round fixes. Semantics converts silent errors into fixable ones.
3. **Clean small schemas don't need us** (fan_trap flat at 0.88) —
   consistent with the published literature (benefit concentrates in
   schema complexity) and with our positioning claims.
4. **The base ontology graph adds NOTHING measurable over the flat
   semantic layer on this workload** -- and now scores slightly below it,
   0.76 against 0.84, a two-question difference on 38. Read as flutter in
   the band rather than as the graph actively hurting: the gate reports this
   condition for exactly that reason and does not assert on it.

## Gate verdict

The ontology-skeptic judge's prediction is CONFIRMED BY DATA: the flat
layer (routing + domains + FK graph + required filters) already carries
the value; the graph re-encoding adds form, not information, for this
workload. **The LLM enrichment projection stays INTERNAL. The deterministic
base graph remains as plumbing** (join-path computation, MCP navigation,
provenance-anchored derivation) — cheap, honest, useful as infrastructure,
not sold as a product layer.

Re-open trigger: a workload heavy in multi-hop entity questions (the
data.world-style regime) at a design partner; re-run this ablation on
their CQ suite before any repositioning.

## Residual gap (carried to M6)

Absolute pass-rates (0.84 on messy) remain answerer-limited (Haiku one-shot;
strict execution-equality scoring): the M6 benchmark adds a stronger-model
row and per-category failure breakdown before any external claim. The headroom
is smaller than it was when this paragraph was first written, because the
figure it was written about was stale, not because the answerer improved.

## Harness quality gates (also measured)

- Skeptic (Sonnet, adversarial) rejects seeded-bad CQs: 6/6 = 1.00 (gate >=0.8)
- Generator (Haiku) CQs surviving the skeptic: 11/12 = 0.92 (gate >=0.5)
