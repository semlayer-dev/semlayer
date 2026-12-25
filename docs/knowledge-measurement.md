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
| messy_mart | claude-haiku-4-5-20251001 | 0/14 (0.0) | 8/14 (0.571) | 1/14 (0.071) |

Measured 2026-12-25 on `main` after 61d274f, which reports engine 0.7.0b8
and is not a release. The answers are recorded, so the command replays them
without a key. Numbers go here from the command's output, with what produced
them, whichever way they fall.

## What the first measurement found, and what changed

The first run, on the same questions, scored 0/14, 2/14 and 0/14.

The `layer` arm scoring 0 is the design working: every question needs the
cancelled-order rule, and that arm does not have it.

`layer+accepted` had the rule and used it: in 12 of its 14 answers the agent
applied `sts_cd <> 'X'`, and on the fiscal-year questions it put February
through April in the right year. It still scored 2, because in those same 12
answers it also applied the analyst's advisory filter,
`src_sys_id <> 'LEGACY'`, which no expected answer applies. The context was
printing that filter on a line that began `required_filter [advisory; all
queries]`, under a prompt whose first rule is to apply every
`required_filter` even when the question seems to contradict it. The agent
obeyed the label. Re-scoring the recorded SQL with that one predicate
removed, and changing nothing else, gave 13 of 14.

So the renderer changed: an advisory filter now gets its own line,
`advisory_filter [all queries]: ...`, ending with the instruction to leave
it out unless the question asks for it and to name it as a caveat. Required
filters render exactly as before, so no other recording moved. The
re-measured numbers are the table above.

They are not 13 of 14. In 4 of the accepted arm's 14 answers the agent
applied the advisory filter anyway, with the instruction in front of it;
in the overlay arm, where there is no required filter beside it to compare
against, it did so in 8 of 14. Telling a model that a filter is optional
helps; it does not settle the matter. Of the other accepted-arm failures,
one (MM-30) is not about knowledge at all: the agent summed the order
header's `tot_amt` across a join to order lines, which multiplies every
order by its line count and over-counts 3.7 times. The same SQL summing
`line_amt` passes. The linter names this `fanout_aggregate`; the knowledge
arms run without the lint repair round, so nothing caught it. The other
(MMK-2) read "fiscal Q1" as the calendar quarter despite the note, a plain
miss of the knowledge.

An earlier version of this page said MM-30 failed because an accepted
proposal (cancelled lines are not revenue) contradicted its expected
answer. That was wrong: the fixture has no cancelled lines inside live
orders, so that filter changes no total, and the expected SQL stands.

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
  knowledge, and it is counted; the first measurement above shows it was
  nearly the whole cost, and the second that it has not gone away.
- `routing_avoid` is barely tested. An agent that reads the monthly summary's
  columns can see for itself that there is no store in it.
