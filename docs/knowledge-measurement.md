# Does authored knowledge change the answers?

You have written notes, filters and routing over a layer, and somebody has
reviewed them. Before you ask a second team to do the same, you want to know
whether it made any difference to the answers an agent gives.

The [published benchmark](benchmark.md) cannot tell you. It compares a raw
schema with an inferred layer, and most of its questions can be answered
without anybody adding anything. This one asks only the questions that cannot:

```bash
python -m semlayer.benchmark --arms knowledge
```

Run it from a clone: it needs `fixtures/`. `--json` prints the same results
with the failed questions listed per arm.

## The questions

A question is in when its competency-question suite tags it `knowledge`. The
tag says what a person has to have told the layer, because the question does
not:

| Tag | The question relies on | Example |
|---|---|---|
| `required_filter` | A rule about which rows count | "What was total order revenue?" Cancelled orders do not count |
| `usage_note` | A convention written down nowhere in the warehouse | "... in the fiscal Q1 that began in 2024?" The fiscal year starts on February 1 |
| `routing_avoid` | Being told which table not to use | "... monthly order revenue by store?" The monthly summary has no store key |

A question that states its own rule ("excluding cancelled orders") is not
tagged, and neither is one whose expected answer differs from what the
authored rule says.

Tagged questions from the published suite stay in
`fixtures/cqs/messy_mart.yaml`. Questions written for this measurement are in
`fixtures/cqs/messy_mart_knowledge.yaml`, so the published table still counts
the questions it always did.

## The three arms

| Arm | What the agent reads |
|---|---|
| `layer` | The layer with table knowledge, routing, proposals and review notes removed |
| `layer+accepted` | The same, after its owner promoted the analyst's annotations and accepted every pending proposal, theirs and those the layer already held. One rejected earlier stays rejected |
| `layer+overlay` | The same, with the analyst's annotations laid over it, unreviewed and marked `[private]`. Their proposals are not in it: a proposal changes nothing until somebody accepts it |

The arms start from one layer and differ only in what people wrote. That
layer is the fixture's hand-written gold, not an inferred one: the annotations
are about it, and inference finds the cancelled-order rule in this warehouse
without being told, which would hide what is being measured.

Everything else is the benchmark's `semantic` condition: the same context
rendering, the same prompt, one repair round, and answers scored by running
them against the gold SQL.

## Without a key

Answers are replayed from recordings. With `ANTHROPIC_API_KEY=` empty, a
question with no recording is counted in `cassette_miss` and not scored, and
the command still exits 0. An arm with any misses has no pass rate, because a
rate over the answers that happen to be recorded is a different measurement.
With a key set, the missing answers are asked for and recorded, which costs
money.

## Results

| Fixture | Answerer | `layer` | `layer+accepted` | `layer+overlay` |
|---|---|---|---|---|
| messy_mart | claude-haiku-4-5 | not yet measured on release X | not yet measured on release X | not yet measured on release X |

Numbers go here from the command's output, with the release that produced
them, whichever way they fall.

## What it does not tell you

- It is one small set of questions over one synthetic warehouse. One answer
  moves a pass rate by several points.
- The questions were chosen because knowledge should matter to them. A
  difference here is not a difference on everything people ask.
- `layer+overlay` lacks the cancelled-order rule, which is still a proposal
  there. It should do no better than `layer` on questions that need only that.
- The annotations include an advisory filter that no expected answer applies:
  it leaves out orders migrated from a legacy system. An agent that applies it
  gets a wrong total in both arms that have it. That is a cost of the
  knowledge, and it is counted.
- `routing_avoid` is barely tested. An agent that reads the monthly summary's
  columns can see for itself that there is no store in it.
