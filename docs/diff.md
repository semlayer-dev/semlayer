# Read what changed, and fold a copy back (`diff`, `merge`)

A pull request changes `layer.yaml`, and git shows it as hundreds of lines.
Somewhere in them a column may have lost its certification. Ask for the
changes by object instead:

```bash
semlayer diff before.yaml after.yaml
```

```
# before.yaml -> after.yaml: 5 differences

## Lifecycle
- ord_hdr.tot_amt: inferred -> reviewed

## On reviewed or certified objects
- ord_hdr.tot_amt description: changed
  - "Equals SUM(ord_ln.line_amt) for the order; fans out if joined to ord_ln without de-duplication."
  + "Order total after discounts, before tax."
- ord_hdr.tot_amt provenance: added
  + human ana 2026-12-24 (description): set: description, replacing: Equals SUM(ord_ln.line_amt) for the order; fans out if joined to ord_ln without de-duplication.

## Everything else
- ord_hdr provenance: changed
  + human ana 2026-12-24 (description): added to description
- ord_hdr description: added
  + "One row per order, cancelled ones included."
```

The order is the order to read it in. Lifecycle comes first, because that is
what tells an agent how far to trust an object. Moving a table to another place
in the file is not a difference. Long values are cut near where they part;
`--json` has them whole.

It exits 1 when the layers differ, 0 when they do not, and 2 when a file cannot
be read. To read a change already committed:

```bash
git show main:layer.yaml > /tmp/main.yaml
semlayer diff /tmp/main.yaml layer.yaml
```

With `--json`, `changes` is a list of:

| Key | |
|---|---|
| `where` | The object: `ord_hdr`, `ord_hdr.tot_amt`, `metrics/revenue`, `routing: daily sales`, `proposals/p-faffee39`. Fields of the document itself are on `semantic_layer` |
| `field` | The field, or null when the whole object was added or removed |
| `old`, `new` | The values, null where there is none |
| `kind` | `added`, `removed`, `changed` or `lifecycle` |
| `protected` | True when the object is `reviewed` or `certified` on either side |

## Before you copy the file

A copy starts going stale the day you make it: the owner re-infers, somebody
certifies a table, and yours has neither. Most of the time you do not need one.

| You want to | Do this |
|---|---|
| Note something for yourself, over a layer you do not own | [`annotate --private`](annotate.md#a-layer-you-do-not-own) |
| Suggest a filter, a type or a deprecation | The same command; it is recorded as a proposal |
| Give the owner what you wrote | [`promote`](promote.md) |
| Rewrite many descriptions offline, or try another routing table | A copy, on a git branch |

## Folding a copy back

```bash
semlayer merge layer.yaml mine.yaml -o merged.yaml
semlayer diff layer.yaml merged.yaml
```

`layer.yaml` is not changed unless you name it after `-o`. The merge goes by
signature, because your copy also holds everything you never touched, as it was
when you made it:

| In your copy | In the result |
|---|---|
| A field a person or an agent signed | Taken, even where the layer's object is `reviewed` or `certified` |
| A field that differs and is not signed | The layer's is kept, and the report lists yours |
| A field somebody has signed in the layer since | The layer's is kept, and listed |
| Signed on both sides since | Yours is taken, and listed. Notes, synonyms, filters, saved queries and routing entries from both sides are kept |
| A table, column, metric or other object the layer lacks | Added |
| Nothing: you deleted it, or your file is partial | Nothing. The layer keeps it |
| A lifecycle | Moves up only: `inferred`, `reviewed`, `certified`, `deprecated`. `orphaned` is never taken or undone |
| A verdict on a pending proposal | Taken. One already decided in the layer stands |

SQL types, row counts and sources always stay the layer's: the warehouse says
what those are.

`semlayer annotate` and `semlayer review` sign what they write. If you edit the
YAML by hand, sign it yourself, on the object you changed:

```yaml
provenance:
  - {signal: human, by: ana, date: "2026-12-24", field: description}
```

An entry with no `field` signs the whole object. Domains, conventions and the
document's own description have no place for a signature, so a changed one is
listed in the report and left for you to edit in the result.

`merge --policy reinfer` is for the other kind of second file, a fresh
inference saved with `infer -o`. It applies the rules of
[`infer --into`](review.md), which never replace reviewed content.

Neither command merges a [hub](sets.md). Merge the member's own file.

## When both sides moved a lot

Let git merge the text, then read the result against each parent:

```bash
git merge their-branch
semlayer validate layer.yaml

git show HEAD^1:layer.yaml > /tmp/ours.yaml
git show HEAD^2:layer.yaml > /tmp/theirs.yaml
semlayer diff /tmp/ours.yaml layer.yaml      # what the merge brought in
semlayer diff /tmp/theirs.yaml layer.yaml    # what it kept of yours
```

`validate` is the gate: a text merge can leave a metric naming a column that
the other side renamed. A lifecycle that moves down in either diff is the thing
to stop on.
