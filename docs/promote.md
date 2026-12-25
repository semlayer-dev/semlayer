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

Or do it yourself, from a checkout of their repository, and
[open a pull request](#as-a-pull-request). Without `--from` it reads your own
file for that layer.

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

## See what it changes

`--diff` prints the difference by object after the report, in the form
[`semlayer diff`](diff.md) uses. With `--dry-run` you read it before anything
is written:

```bash
semlayer promote layer.yaml --from ana.yaml --dry-run --diff
```

## As a pull request

```bash
semlayer promote layer.yaml --pr --dry-run    # says what it would do
semlayer promote layer.yaml --pr
```

```
opened https://github.com/acme/warehouse/pull/42 from semlayer/promote-ana-20261224
```

It makes a branch named after the author and the day, commits the promoted layer
to it, pushes it, and opens the pull request with [`gh`](https://cli.github.com).
The pull request is against the branch you are on. It contains:

- one commit, which changes the layer file and nothing else. Other files you
  have modified or staged are left alone
- the report as its description, and the diff too if you add `--diff`

Your checkout stays on its branch, and the layer file in it does not change until
you pull the merge.

Without `gh`, or in a repository with no remote, it stops after the commit and
prints the commands to run. If the push or `gh` fails, the branch is kept and the
error says what is left to run.

It refuses, and writes nothing, when:

| | Why |
|---|---|
| The layer file has uncommitted changes | They would end up in the pull request. Commit or stash them first |
| Your branch has commits that are not on the remote | The pull request would publish them. Push them first |
| The layer is not tracked by git, or not in a repository | There is nothing to compare with |
| A merge is in progress | Finish it first |
| Today's branch for this author exists | Merge or delete that one first |

## From a conversation

"Share my notes with the team" makes your assistant call
[`promote_knowledge`](mcp.md#telling-it-what-you-know), which does what `promote`
does with your own file, to the layer file the session loaded or another copy
you name. It can report first with `dry_run`. It does not open pull requests.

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
| `--diff` | Print what changes in the layer, object by object |
| `--pr` | Commit to a branch of its own and open a pull request |
| `--by NAME` | Used when the annotations name no author. Default: `git config user.name` |
| `--json` | The report as one object, with `changes` as `diff --json` has them, and `pull_request` with `--pr` |

## Hubs

You can keep annotations over a [hub](sets.md), addressing tables as
`member/table`. You cannot promote them: the tables live in the member files,
which a hub never edits. To hand notes over, annotate the member's file and
promote to that.

A session on a hub shows only the proposals recorded on the hub itself. One
pending in a member's file is shown, and answered, in that member.
