# Hand your annotations to the layer's owner (`promote`)

You have been keeping notes over the finance team's layer for a month. Half of
them would help everyone who asks about orders, and you think one filter should
be mandatory. You cannot edit their file, and they should not have to retype
yours.

Send them your annotations file. They run:

```bash
semlayer promote layer.yaml --from ana.yaml --dry-run
semlayer promote layer.yaml --from ana.yaml
```

```
# Promote report

## Annotations written
- ord_hdr: usage_notes
- routing: daily sales: use

## Proposals added (pending; answer them with `semlayer review`)
- p-faffee39 required_filter on ord_hdr

## Not promoted
- cust_addr: hidden applies to its reader only

saved layer.yaml
```

Or do it yourself on a branch of their repository and open a pull request: the
diff is the notes, and the proposals waiting for an answer. Without `--from` it
reads your own file for that layer.

It reads and writes files. No warehouse, no model.

## What goes where

| In your file | In the layer |
|---|---|
| Notes, synonyms, context, saved queries, advisory filters | Added beside what is there, with your name. A saved query stays unverified |
| A description | Written where there is none. Where there is one, it becomes a proposal to replace it |
| Routing (`use`) | Added to the intent, except for a table the layer says to avoid for it |
| A proposal | Added to `proposals`, pending. Nothing uses it until it is accepted |
| `hidden` | Not promoted. It was about your listings |

Promoting marks nothing as `reviewed`. Accepting a proposal does:

```bash
semlayer review layer.yaml --answer "p-faffee39=accept"
```

[Proposals in review](review.md#proposals) covers that side. The owner can
answer before opening the pull request, so that one change carries the notes
and the verdicts, or merge first and let the team see the proposals pending.

## After it is merged

Your next session reads the new layer. Your notes are in it for everyone, so
they are no longer marked as yours. An accepted filter now applies to your
numbers and to everybody else's; until then it changed neither. `status` in
your assistant lists each of your proposals that has been decided, by whom, and
the note they left.

When the owner re-infers with `infer --into`, what you wrote stays, along with
every proposal and its verdict. If the warehouse has dropped a column you
described, the layer marks it `orphaned` and keeps your words there.

## Running it again

Promoting the same file twice changes nothing the second time. A proposal is
recognised by its content, so one the owner has already rejected is reported as
rejected and not asked again, whoever proposes it next.

Your file is never modified. Once a proposal is decided in the layer, it stops
showing as pending for you.

A row whose table or column has gone from the layer, or is `orphaned` in it, is
listed under `base_missing` and left out. Annotations made over a different layer are
refused: the file names its base, and both the name and the warehouse must
match.

| Option | |
|---|---|
| `--from FILE` | The annotations. Default: your own file for this layer |
| `--dry-run` | Print the report, write nothing |
| `--by NAME` | Used when the annotations name no author. Default: `git config user.name` |
| `--json` | The report as one object |

## Hubs

You can keep annotations over a [hub](sets.md), addressing tables as
`member/table`. You cannot promote them: the tables live in the member files,
which a hub never edits. To hand notes over, annotate the member's file and
promote to that.

A session on a hub shows only the proposals recorded on the hub itself. One
pending in a member's file is shown, and answered, in that member.
