"""A promotion shown as a diff, and opened as a pull request.

The repository and its remote are directories, and `gh` is a script that
writes down what it was asked. Nothing here reaches a network.
"""

import datetime as dt
import json
import os
import shutil
import subprocess

import pytest
import yaml

from semlayer import overlay, pull_request
from semlayer.cli import main
from semlayer.session import save_document
from semlayer.validate import validate_document

DAY = dt.date.today()
BRANCH = f"semlayer/promote-ana-o-hara-{DAY:%Y%m%d}"


def _layer():
    return {"semantic_layer": {
        "spec_version": "0.7.0", "name": "shop", "warehouse": "duckdb:shop.duckdb",
        "tables": [{"name": "orders", "source": "main.orders", "columns": [
            {"name": "id", "sql_type": "INTEGER"}, {"name": "sts", "sql_type": "VARCHAR"}]}]}}


def _git(where, *args):
    return subprocess.run(["git", *args], cwd=where, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture(autouse=True)
def _own_git(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    (tmp_path / "gitconfig").write_text(
        "[user]\n name = Owner\n email = owner@example.com\n[init]\n defaultBranch = main\n")


@pytest.fixture
def repo(tmp_path):
    """A checkout with a committed layer, pushed to a bare repository beside it."""
    root = tmp_path / "repo"
    save_document(root / "semantic" / "layer.yaml", _layer())
    (root / "other.txt").write_text("a\n")
    _git(tmp_path, "init", "--quiet", "--bare", "remote.git")
    _git(root, "init", "--quiet")
    _git(root, "add", ".")
    _git(root, "commit", "--quiet", "-m", "first")
    _git(root, "remote", "add", "origin", str(tmp_path / "remote.git"))
    _git(root, "push", "--quiet", "-u", "origin", "main")
    return root


@pytest.fixture
def notes(tmp_path):
    doc = overlay.new(_layer(), "Ana O'Hara")
    doc["semantic_annotations"]["tables"] = [
        {"ref": "orders", "usage_notes": ["Closes on the 5th."]}, {"ref": "gone",
                                                                   "usage_notes": ["x"]}]
    overlay.save(tmp_path / "ana.yaml", doc)
    return tmp_path / "ana.yaml"


@pytest.fixture
def path_with(tmp_path, monkeypatch):
    """PATH with git on it, and `gh` only when a script for it is given."""
    folder = tmp_path / "bin"
    folder.mkdir()
    for tool in ("git", "sh", "cat", "sed", "env"):
        os.symlink(shutil.which(tool), folder / tool)

    def set_up(gh=None):
        if gh:
            (folder / "gh").write_text(f"#!/bin/sh\n{gh}\n")
            (folder / "gh").chmod(0o755)
        monkeypatch.setenv("PATH", str(folder))
        return tmp_path

    return set_up


@pytest.fixture
def gh(path_with, tmp_path):
    path_with(f'for a in "$@"; do printf "%s\\n" "$a"; done > "{tmp_path}/argv"\n'
              f'cat > "{tmp_path}/body"\necho https://example.com/pull/7')
    return tmp_path


def _args(repo, notes, *more):
    return ["promote", str(repo / "semantic" / "layer.yaml"), "--from", str(notes), *more]


def _untouched(repo, tmp_path):
    assert _git(repo, "branch", "--format=%(refname:short)") == "main"
    assert _git(repo, "symbolic-ref", "--short", "HEAD") == "main"
    assert _git(tmp_path / "remote.git", "branch", "--format=%(refname:short)") == "main"
    assert not (tmp_path / "argv").exists()


# ---------- --diff ----------


def test_diff_follows_the_report(repo, notes, capsys):
    assert main(_args(repo, notes, "--diff")) == 0
    out = capsys.readouterr().out
    assert out.index("# Promote report") < out.index("# before -> after") < out.index("saved ")
    assert "- orders knowledge" in out and "Closes on the 5th." in out
    assert main(_args(repo, notes, "--diff")) == 0
    assert "no differences" in capsys.readouterr().out


def test_json_carries_the_changes(repo, notes, capsys):
    assert main(_args(repo, notes, "--json", "--dry-run")) == 0
    out = json.loads(capsys.readouterr().out)
    assert "pull_request" not in out
    assert {c["where"] for c in out["changes"]} == {"orders"}
    assert set(out["changes"][0]) == {"where", "field", "old", "new", "kind", "protected"}


# ---------- --pr ----------


def test_pr_commits_the_layer_alone_and_opens_it(repo, notes, gh, capsys):
    layer = repo / "semantic" / "layer.yaml"
    before = layer.read_bytes()
    (repo / "other.txt").write_text("b\n")
    (repo / "staged.txt").write_text("c\n")
    _git(repo, "add", "staged.txt")
    assert main(_args(repo, notes, "--pr", "--diff")) == 0
    assert f"opened https://example.com/pull/7 from {BRANCH}" in capsys.readouterr().out

    # the branch has one commit, holding the promoted layer and nothing else
    assert _git(repo, "diff", "--name-only", "main", BRANCH) == "semantic/layer.yaml"
    assert _git(repo, "rev-list", "--count", f"main..{BRANCH}") == "1"
    promoted = yaml.safe_load(_git(repo, "show", f"{BRANCH}:semantic/layer.yaml"))
    assert promoted["semantic_layer"]["tables"][0]["knowledge"]["usage_notes"] == [
        "Closes on the 5th."]
    assert validate_document(promoted).ok
    title, _, report = _git(repo, "log", "-1", "--format=%B", BRANCH).partition("\n\n")
    assert title == f"semlayer promote: Ana O'Hara, {DAY} (1 written, 0 proposed)"
    assert report.startswith("# Promote report") and "- orders: usage_notes" in report
    assert _git(gh / "remote.git", "rev-parse", BRANCH) == _git(repo, "rev-parse", BRANCH)

    # the checkout is as it was
    assert layer.read_bytes() == before
    assert _git(repo, "symbolic-ref", "--short", "HEAD") == "main"
    assert _git(repo, "status", "--porcelain").split("\n") == ["M other.txt", "A  staged.txt"]

    assert (gh / "argv").read_text().splitlines() == [
        "pr", "create", "--base", "main", "--head", BRANCH, "--title", title,
        "--body-file", "-"]
    body = (gh / "body").read_text()
    assert body.startswith(f"## semlayer promote, {DAY}\n\nNotes and proposals from Ana O'Hara")
    assert "```\n# Promote report" in body and "# before -> after" in body


def test_pr_without_gh_leaves_the_commands(repo, notes, path_with, tmp_path, capsys):
    path_with()
    assert main(_args(repo, notes, "--pr")) == 0
    out = capsys.readouterr().out
    assert f"committed to branch {BRANCH}" in out and "gh is not installed" in out
    assert f"  git push -u origin {BRANCH}\n" in out
    assert f"  gh pr create --base main --head {BRANCH} --fill\n" in out
    assert _git(repo, "rev-list", "--count", f"main..{BRANCH}") == "1"
    assert _git(tmp_path / "remote.git", "branch", "--format=%(refname:short)") == "main"


def test_pr_without_a_remote_leaves_the_commands(repo, notes, gh, capsys):
    _git(repo, "remote", "remove", "origin")
    assert main(_args(repo, notes, "--pr", "--json")) == 0
    pr = json.loads(capsys.readouterr().out)["pull_request"]
    assert pr["committed"] and not pr["opened"] and "no remote" in pr["blocked"]
    assert not (gh / "argv").exists()


def test_dry_run_says_what_would_happen(repo, notes, gh, capsys):
    assert main(_args(repo, notes, "--pr", "--dry-run")) == 0
    out = capsys.readouterr().out
    assert f"would commit semantic/layer.yaml to a new branch {BRANCH}" in out
    assert f"git push -u origin {BRANCH}" in out and "gh pr create" in out
    assert "not changed" in out
    _untouched(repo, gh)
    assert _git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("dry", [[], ["--dry-run"]])
def test_a_layer_with_other_changes_is_refused(repo, notes, gh, capsys, dry):
    layer = repo / "semantic" / "layer.yaml"
    layer.write_text(layer.read_text() + "# mine\n")
    held = layer.read_bytes()
    assert main(_args(repo, notes, "--pr", *dry)) == 2
    assert "has uncommitted changes" in capsys.readouterr().err
    assert layer.read_bytes() == held
    _untouched(repo, gh)


def test_an_untracked_layer_and_no_repository_are_refused(repo, notes, gh, tmp_path, capsys):
    save_document(repo / "new.yaml", _layer())
    assert main(["promote", str(repo / "new.yaml"), "--from", str(notes), "--pr"]) == 2
    assert "not tracked" in capsys.readouterr().err
    save_document(tmp_path / "loose.yaml", _layer())
    assert main(["promote", str(tmp_path / "loose.yaml"), "--from", str(notes), "--pr"]) == 2
    assert "git repository" in capsys.readouterr().err
    _untouched(repo, gh)


def test_commits_nobody_pushed_are_not_published(repo, notes, gh, capsys):
    _git(repo, "commit", "--quiet", "--allow-empty", "-m", "private work")
    assert main(_args(repo, notes, "--pr")) == 2
    assert "1 commit(s) that are not on the remote" in capsys.readouterr().err
    _untouched(repo, gh)


def test_a_second_one_the_same_day_is_refused(repo, notes, gh, capsys):
    assert main(_args(repo, notes, "--pr")) == 0
    assert main(_args(repo, notes, "--pr")) == 2
    assert f"{BRANCH} already exists" in capsys.readouterr().err


def test_a_commit_a_hook_refuses_leaves_nothing_behind(repo, notes, gh, capsys):
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho no such luck >&2\nexit 1\n")
    hook.chmod(0o755)
    assert main(_args(repo, notes, "--pr")) == 2
    assert "no such luck" in capsys.readouterr().err
    _untouched(repo, gh)
    assert _git(repo, "status", "--porcelain") == ""


def test_when_gh_fails_the_branch_is_kept_and_the_rest_is_said(repo, notes, path_with, capsys):
    tmp = path_with("echo not logged in >&2; exit 4")
    assert main(_args(repo, notes, "--pr")) == 2
    err = capsys.readouterr().err
    assert "not logged in" in err and "--fill" in err and "git push" not in err
    assert _git(tmp / "remote.git", "rev-parse", BRANCH) == _git(repo, "rev-parse", BRANCH)


def test_nothing_new_makes_no_branch(repo, notes, gh, capsys):
    assert main(_args(repo, notes)) == 0
    _git(repo, "commit", "--quiet", "-am", "promoted")
    _git(repo, "push", "--quiet")
    capsys.readouterr()
    assert main(_args(repo, notes, "--pr")) == 0
    assert "no pull request" in capsys.readouterr().out
    _untouched(repo, gh)


def test_a_detached_checkout_comes_back_to_its_commit(repo, notes, gh):
    _git(repo, "checkout", "--quiet", "--detach")
    here = _git(repo, "rev-parse", "HEAD")
    assert main(_args(repo, notes, "--pr")) == 0
    assert _git(repo, "rev-parse", "HEAD") == here
    assert _git(repo, "branch", "--show-current") == ""
    assert "--base" not in (gh / "argv").read_text().splitlines()


@pytest.mark.parametrize("author,slug", [
    ("Ana O'Hara", "ana-o-hara"), ("claude-code/opus", "claude-code-opus"),
    ("--x..", "x"), ("山田", "unnamed"), (None, "unnamed")])
def test_branch_names(author, slug):
    assert pull_request.branch_name(author, dt.date(2026, 12, 24)) == (
        f"semlayer/promote-{slug}-20261224")


def test_the_body_fits_and_its_fences_hold():
    body = pull_request._body("l.yaml", "ana", "a ``` b", "x" * 90_000, DAY)
    assert len(body) < 65_536 and "cut here" in body
    assert "````\na ``` b\n````" in body


def test_diff_and_merge_record_events_with_counts_only(tmp_path, repo, monkeypatch, capsys):
    from semlayer import telemetry

    seen = []
    monkeypatch.setattr(telemetry, "_pending", {})
    monkeypatch.setattr(telemetry, "record", lambda event, **f: seen.append(
        {**telemetry._pending, **f}))
    monkeypatch.setattr(telemetry, "flush", lambda: None)
    layer = str(repo / "semantic" / "layer.yaml")
    assert main(["diff", layer, layer]) == 0
    assert main(["merge", layer, layer, "-o", str(tmp_path / "out.yaml")]) == 0
    from semlayer.telemetry_schema import serialize

    sent = [serialize(e) for e in seen]
    assert [(e["command"], e["tables"], e["columns"]) for e in sent] == [
        ("diff", "1_5", "1_50"), ("merge", "1_5", "1_50")]
    assert "orders" not in json.dumps(sent) and str(tmp_path) not in json.dumps(sent)
    assert serialize({"command": "maintain"}) == {"command": "maintain"}
