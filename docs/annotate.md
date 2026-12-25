# Add what you know to a layer you already have (`annotate`)

Your layer exists. On Tuesday somebody sends you the finance handbook, or you
remember that nobody should be counting cancelled orders. Neither is a reason
to scan the warehouse again.

`semlayer annotate` writes into the layer file on disk. It opens no warehouse
connection, and it changes the file in place, so the result is a diff you can
read and commit.

## Documents

```bash
semlayer annotate layer.yaml --context finance-handbook.md exports/dictionary.csv
```

It takes the same files, directories and globs as
[`infer --context`](context-priors.md), and the same rule holds: documents
fill gaps, and never override what the layer already says with confidence.

| Input | With `--no-llm` | With a model |
|---|---|---|
| Dictionary rows (`.csv` / `.tsv`) | Column descriptions where there are none. A `type` or `semantic_type` column (below) | Same |
| Claims a pattern can prove, in prose | Decodes (`X = Cancelled`) for values the data has, and ratios (`aov = orders.total / orders.cnt`) | Same |
| Everything else in prose | Nothing | For each table the text names: a description if it has none, descriptions for its undescribed columns, and up to 10 usage notes of 300 characters each |

A dictionary row needs a description to be read at all, even when it also
carries a type.

**Types.** A dictionary's type is applied when its value is spec vocabulary
(`monetary_value`, or `monetary_value/measure` with a role) and the column has
no type yet or one below the 0.7 review threshold. It is written with
confidence 0.6, so it still counts as unreviewed. If the layer already agrees,
the agreement is recorded. If the layer disagrees and is confident, or a person
has reviewed the column, the layer stands and the disagreement is queued for
[review](review.md). Other values, such as `VARCHAR(20)`, are listed in the
report and not applied.

**Sentences that would change an answer are reported, not written.** When the
handbook says "exclude cancelled orders from revenue", the model returns it as
a filter statement and the report prints it:

```
stated in the documents, not written (state the ones that hold with `semlayer annotate LAYER filter|deprecate|route`): 1
  [filter] ord_hdr: Exclude cancelled orders from revenue.
```

You decide whether it holds, and state it with one of the commands below.

| Option | |
|---|---|
| `--no-llm` | Only what the first two rows of the table above can do. Sends nothing to a model |
| `--model ID` | As on `infer` |
| `--no-llm-cache` | As on `infer` |
| `--by NAME` | Recorded beside the document's name on what the model read |
| `--json` | The report as one object |

Without `--no-llm`, the matching sections of your documents are sent to your
LLM provider, one call per table they name, along with that table's name and
the names and SQL types of columns that need a description. No cell values are
sent. Don't pass files containing secrets.

## One statement

```bash
semlayer annotate layer.yaml note ord_hdr "Finance closes the books on the 5th; the prior month is final after that."
semlayer annotate layer.yaml describe ord_hdr.rep_id "The rep who owned the account when the order was placed."
semlayer annotate layer.yaml synonym metrics/total_order_revenue "sales,turnover"
semlayer annotate layer.yaml filter ord_hdr --expr "sts_cd <> 'X'" --required --reason "Revenue never counts cancelled orders."
semlayer annotate layer.yaml deprecate cust_addr --replacement cust_mstr --reason "Addresses moved to the customer master."
semlayer annotate layer.yaml route --intent "daily sales" --use dly_sls_agg --avoid ord_ln:"line grain double-counts orders"
semlayer annotate layer.yaml fk ord_hdr.rep_id --references sls_rep_dim.rep_id
semlayer annotate layer.yaml type ord_hdr.sts_cd status_code/dimension
semlayer annotate layer.yaml query ord_hdr --question "Revenue by month" --sql revenue.sql
```

Each prints one line saying what happened:

```
reviewed: filter on ord_hdr
```

- **applied**: words and names. Nothing compiles from them, so the object's
  lifecycle does not change.
- **reviewed**: a claim that joins, metrics or agents act on. The object is
  marked `reviewed`, as a [review](review.md) verdict would, and re-inference
  keeps it.
- **refused**: nothing was written, and the line says what would be accepted.
  The exit code is 1.

| Statement | Writes | Outcome | Refuses |
|---|---|---|---|
| `note` | a usage note on the table | applied | an eleventh note. Longer than 300 characters is cut, and says so |
| `describe` | the description | applied; **reviewed** when it replaces one, with the old text kept in provenance | |
| `synonym` | other names | applied | |
| `filter` | a required filter; advisory unless you pass `--required` | applied; **reviewed** with `--required` | anything but one true/false condition over that table's own columns: a subquery, another table, an unknown column, an aggregate |
| `deprecate` | lifecycle, replacement and reason | reviewed | a replacement that does not exist, or is itself deprecated |
| `route` | which tables answer an intent; replaces an entry with the same intent | reviewed | routing to a deprecated table |
| `fk` | the key and the join. Any other join from that column is deprecated | reviewed | a column that does not exist on either side |
| `type` | the semantic type and role, as `set` does in review | reviewed | words outside the spec vocabulary |
| `query` | a verified question and its SQL | reviewed | SQL that is not one SELECT, does not read the table, or fails [`semlayer lint`](../README.md) with an error |

Every write is recorded in provenance with the date and your name: `--by`, or
`git config user.name`. `semlayer review layer.yaml --decisions` lists those on
tables, columns, metrics and joins. SQL is read in the dialect of the layer's
`warehouse`, or DuckDB when the layer does not record one. A statement that
would leave the file invalid is refused too: a column that a metric sums cannot
be retyped as a code.

Saying the same thing twice writes nothing the second time.

A [hub](sets.md) holds no tables of its own, so annotate the member file.

## What is not here yet

- **Private annotations.** Everything above writes to the layer file, so it is
  for someone who owns that file. Notes only you see, over a layer you can only
  read, are coming.
- **Proposals.** A claim you cannot write yourself, sent to the layer's owner as
  a review question, is coming. So is turning the sentences a document reports
  into those questions.
- **Applied notes across re-inference.** `infer --into` keeps reviewed objects.
  On a table that is not reviewed, it can replace applied notes, synonyms and
  advisory filters when it writes that table's knowledge again. Read the diff
  before you commit it.
