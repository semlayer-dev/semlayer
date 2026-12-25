# SPDX-License-Identifier: FSL-1.1-ALv2
"""A promotion as a pull request, for a layer that lives in a git repository.

The owner of a layer reviews changes to it the way they review everything
else, so a promotion should arrive as a branch with one commit on it. The
branch carries the layer file and nothing else: whatever else is modified or
staged in the checkout stays there, and the checkout is left on the branch it
was on.

Every refusal happens in `plan`, before anything is written. The pull request
body has the shape the maintenance workflow in `examples/maintain` uses: a
dated heading, a paragraph on what merging does, and the report as printed.
"""

from __future__ import annotations

import datetime as _dt
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from semlayer.errors import SpecError

_BODY_CHARS = 60_000            # GitHub refuses a body over 65,536
_TIMEOUT_S = 180


def _run(root: Path, args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess:
    given: dict = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
    try:
        # literal, because a file name may hold `*` or start with `:`
        return subprocess.run(args, cwd=root, capture_output=True, text=True, timeout=_TIMEOUT_S,
                              env={**os.environ, "GIT_LITERAL_PATHSPECS": "1"}, check=False,
                              **given)
    except (OSError, subprocess.SubprocessError) as e:
        raise SpecError(f"cannot run {args[0]}: {e}") from e


def _said(r: subprocess.CompletedProcess) -> str:
    return (r.stderr or r.stdout).strip() or f"exit code {r.returncode}"


def _git(root: Path, *args: str, stdin: str | None = None) -> str:
    r = _run(root, ["git", *args], stdin)
    if r.returncode != 0:
        raise SpecError(f"git {args[0]} failed: {_said(r)}")
    return r.stdout.strip()


def _asks(root: Path, *args: str) -> str | None:
    """What git answers, or None when the answer is no."""
    r = _run(root, ["git", *args])
    return r.stdout.strip() if r.returncode == 0 else None


def branch_name(author: str | None, day: _dt.date) -> str:
    """`semlayer/promote-<author>-<YYYYMMDD>`."""
    slug = re.sub(r"[^a-z0-9]+", "-", (author or "").lower()).strip("-") or "unnamed"
    return f"semlayer/promote-{slug}-{day:%Y%m%d}"


@dataclass
class PullRequest:
    """A promotion's branch and pull request: planned, then as far as it got."""

    root: Path
    file: str                       # the layer, relative to the repository
    branch: str
    base: str | None                # the branch the checkout is on; None when detached
    title: str
    report: str
    body: str
    remote: str | None
    blocked: str | None             # why the pull request is left to the user to open
    committed: bool = False
    opened: bool = False
    url: str | None = None
    _start: str = field(default="", repr=False)

    def _create(self, *text: str) -> list[str]:
        onto = ["--base", self.base] if self.base else []
        return ["gh", "pr", "create", *onto, "--head", self.branch, *text]

    def _push(self) -> list[str]:
        return ["git", "push", "-u", self.remote or "origin", self.branch]

    def commands(self) -> list[str]:
        """What opens the pull request once the commit exists, ready to paste.

        `--fill` takes the title and the report from the commit.
        """
        return [shlex.join(self._push()), shlex.join(self._create("--fill"))]

    def as_dict(self) -> dict:
        """For `--json`."""
        return {"branch": self.branch, "base": self.base, "title": self.title,
                "committed": self.committed, "opened": self.opened, "url": self.url,
                "blocked": self.blocked, "commands": [] if self.opened else self.commands()}

    def render(self, dry_run: bool = False) -> str:
        """What happened, or with `dry_run` what would."""
        if self.opened:
            return f"opened {self.url or 'a pull request'} from {self.branch}"
        then = [f"  {c}" for c in self.commands()]
        if not dry_run:
            return "\n".join([f"committed to branch {self.branch}. No pull request was opened: "
                              f"{self.blocked}. From {self.root}:", *then])
        first = [f"would commit {self.file} to a new branch {self.branch}, titled:",
                 f"  {self.title}"]
        if self.blocked:
            return "\n".join([*first, f"and leave these to you, because {self.blocked}:", *then])
        return "\n".join([*first, "and then run:", f"  {shlex.join(self._push())}",
                          f"  {shlex.join(self._create('--title', self.title))}"])

    def open(self, write: Callable[[], None]) -> None:
        """Commit what `write` puts in the layer file, push it, and open the pull request.

        A failure before the commit exists puts the checkout back as it was. A
        failure after it leaves the branch, and the error says how to go on.
        """
        self._commit(write)
        if self.blocked:
            return
        for args, stdin in ((self._push(), None),
                            (self._create("--title", self.title, "--body-file", "-"), self.body)):
            r = _run(self.root, args, stdin)
            if r.returncode != 0:
                todo = self.commands() if args[0] == "git" else self.commands()[1:]
                raise SpecError(f"the promotion is committed to branch {self.branch}, but "
                                f"`{' '.join(args[:3])}` failed: {_said(r)}",
                                hint=f"from {self.root}, run: {' && '.join(todo)}")
        self.opened = True
        self.url = r.stdout.strip().rpartition("\n")[2] or None

    def _commit(self, write: Callable[[], None]) -> None:
        _git(self.root, "checkout", "--quiet", "-b", self.branch)
        try:
            write()
            # named, so that what else is staged is not swept into the commit
            _git(self.root, "commit", "--quiet", "--cleanup=whitespace", "-F", "-", "--",
                 self.file, stdin=f"{self.title}\n\n{self.report}\n")
        except BaseException:
            _git(self.root, "checkout", "--quiet", "HEAD", "--", self.file)
            self._back()
            _git(self.root, "branch", "--quiet", "-D", self.branch)
            raise
        self.committed = True
        self._back()

    def _back(self) -> None:
        to = [self.base] if self.base else ["--detach", self._start]
        _git(self.root, "checkout", "--quiet", *to)


def _repository(layer: Path) -> tuple[Path, str]:
    """The repository holding the layer, and the layer's path in it, or a refusal."""
    top = _asks(layer.parent, "rev-parse", "--show-toplevel")
    if not top:
        raise SpecError(f"--pr needs {layer} to be in a git repository",
                        hint="promote without --pr writes the file where it is")
    root = Path(top)
    file = layer.relative_to(root.resolve()).as_posix()
    if _asks(root, "ls-files", "--error-unmatch", "--", file) is None:
        raise SpecError(f"{file} is not tracked by git in {root}",
                        hint="commit the layer first, so that the pull request shows a change "
                             "to it")
    if _git(root, "status", "--porcelain", "--", file):
        raise SpecError(f"{file} has uncommitted changes, which would end up in the pull request",
                        hint="commit or stash them first")
    if _asks(root, "rev-parse", "--verify", "--quiet", "MERGE_HEAD"):
        raise SpecError(f"a merge is in progress in {root}", hint="finish or abort it first")
    return root, file


def _check_unpublished(root: Path, base: str | None) -> None:
    """Refuse to publish commits nobody asked to publish."""
    ahead = _git(root, "rev-list", "--count", "HEAD", "--not", "--remotes")
    if ahead != "0":
        raise SpecError(f"{base or 'HEAD'} has {ahead} commit(s) that are not on the remote, and "
                        "the pull request's branch would publish them",
                        hint="push them first, or run --pr from a branch that is up to date")


def _fenced(text: str) -> str:
    """`text` in a code fence longer than any run of backticks it holds."""
    ticks = "`" * max(3, 1 + max(map(len, re.findall(r"`+", text)), default=0))
    return f"{ticks}\n{text}\n{ticks}"


def _body(file: str, author: str | None, report: str, changes: str, day: _dt.date) -> str:
    about = (f"Notes and proposals from {author or 'an unnamed author'}, written into `{file}`. "
             "Notes, names and advisory filters take effect for everyone on merge. A proposal "
             "changes nothing until somebody accepts it: merge and leave them pending, or run "
             f"`semlayer review {file}` on this branch first to answer them. Close to discard.")
    out = f"## semlayer promote, {day.isoformat()}\n\n{about}\n\n"
    for text in filter(None, (report, changes)):
        room = _BODY_CHARS - len(out)
        if len(text) > room:
            text = f"{text[:max(0, room)]}\n... cut here; the commit has the rest"
        out += _fenced(text) + "\n\n"
    return out.rstrip() + "\n"


def plan(layer: str | Path, author: str | None, report: str, summary: str,
         changes: str = "") -> PullRequest:
    """Work out the branch and the pull request, refusing where one should not be made.

    `report` is the promotion as printed, `summary` its counts for the title,
    and `changes` a rendered diff to put under the report, when there is one.
    Nothing is written.
    """
    root, file = _repository(Path(layer).resolve())
    day = _dt.date.today()
    author = " ".join((author or "").split()) or None
    branch = branch_name(author, day)
    base = _asks(root, "symbolic-ref", "--short", "--quiet", "HEAD")
    remotes = _git(root, "remote").split()
    remote = "origin" if "origin" in remotes else remotes[0] if remotes else None
    for ref in (f"refs/heads/{branch}", *([f"refs/remotes/{remote}/{branch}"] if remote else [])):
        if _asks(root, "rev-parse", "--verify", "--quiet", ref):
            raise SpecError(f"the branch {branch} already exists",
                            hint="merge or delete the one from earlier today first")
    blocked = ("this repository has no remote" if remote is None
               else "gh is not installed" if shutil.which("gh") is None else None)
    if not blocked:
        _check_unpublished(root, base)
    return PullRequest(
        root=root, file=file, branch=branch, base=base, report=report, remote=remote,
        title=f"semlayer promote: {author or 'unnamed'}, {day.isoformat()} ({summary})",
        body=_body(file, author, report, changes, day), blocked=blocked,
        _start=_git(root, "rev-parse", "HEAD"))
