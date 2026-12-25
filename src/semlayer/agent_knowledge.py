# SPDX-License-Identifier: FSL-1.1-ALv2
"""Writing down what a person says about their data, from inside a conversation.

A person tells their agent something true about a table: finance closes on the
5th, cancelled orders are not revenue. `semlayer.session` can record it, in
that person's own annotations and never in the shared layer. This module is
the part a chat needs around that: who said it, what to tell the user after,
and asking before a document's text leaves the machine.

Nobody can verify who is typing, so a statement is signed with a person's name
only when whoever started the server gave one. Otherwise it is signed by the
agent, and the file says so.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from semlayer.session import Session

_CLIENT_CHARS = 60


@dataclass(frozen=True)
class Speaker:
    """Who a statement is recorded as."""

    by: str
    signal: str     # human | agent


def speaker(person: str | None, client: str | None, model: str = "") -> Speaker:
    """The person the server was started for, else the agent as `client/model`."""
    if person:
        return Speaker(person, "human")
    parts = (" ".join((x or "").split())[:_CLIENT_CHARS] for x in (client or "mcp-client", model))
    return Speaker("/".join(p for p in parts if p), "agent")


def parse_value(raw: object) -> object:
    """A statement's value: the object itself, or JSON text of one. Other text stays text."""
    if not isinstance(raw, str):
        return raw
    text = raw.strip()
    if text[:1] in ("{", "["):
        try:
            return json.loads(text)
        except ValueError:
            pass            # a sentence may begin with a bracket
    return text or None


_NEXT = {
    "applied": ("Tell the user once, in words, what you recorded: {kind} on {where}. It is "
                "private to them and in effect now; the shared layer has not changed. Do not "
                "ask them to confirm it."),
    "proposal": ("Read the claim back to the user once, in the structured form you gave it "
                 "({kind} on {where}). It is recorded for the layer's owner to decide and is "
                 "NOT applied: no number has changed, so say so when an answer depends on it. "
                 "Do not ask again. `semlayer promote` hands it to the owner."),
    "refused": ("Nothing was recorded. Correct the statement from `reason` and call "
                "propose_knowledge again. Ask the user only if you cannot tell which table "
                "or column they mean."),
}
_ON_RECORD = ("Nothing new was written, because this is on record. Tell the user what `reason` "
              "says, once.")


def propose(session: Session, statement: dict[str, Any], who: Speaker) -> dict:
    """Record one statement, and say what to tell the user about it."""
    source = (statement.get("evidence") or "").strip()
    out = session.propose(statement["kind"], statement["target"],
                          parse_value(statement.get("value")), statement.get("reason") or "",
                          evidence=[source] if source else None, by=who.by, signal=who.signal)
    if "cell" not in out:
        return out                      # no layer: this is `status`
    if out["written"] or out["cell"] == "refused":
        _count({out["cell"]: 1}, {out["kind"]: 1})
    told = _NEXT[out["cell"]] if out["written"] or out["cell"] == "refused" else _ON_RECORD
    out["next"] = told.format(kind=out["kind"], where=out["where"])
    return out


def _would_send(session: Session, paths: list[str]) -> tuple[list[str], int]:
    """The files whose text a model would read, and for how many tables."""
    from semlayer.annotate import sections_naming
    from semlayer.context import _resolve_paths, load_context

    chunks = load_context(paths).chunks
    names: set[str] = set()
    calls = 0
    for t in (session.base_doc or {})["semantic_layer"].get("tables") or []:
        named = sections_naming(chunks, t["name"]) if t.get("lifecycle") != "orphaned" else []
        names |= {ch.source.partition("#")[0] for ch in named}
        calls += bool(named)
    return [str(p) for p in _resolve_paths(paths) if p.name in names], calls


def _ask_first(session: Session, paths: list[str]) -> dict | None:
    """The question to put to the user before a model reads these files, if one would."""
    from semlayer.errors import SemlayerError

    if session._api_key() is None:
        return None
    try:
        files, calls = _would_send(session, paths)
    except (SemlayerError, OSError) as e:
        return {"written": False, "document": None, "error": str(e),
                "next": "Nothing was read. Ask the user for the right path."}
    if not files:
        return None
    return {"confirm_required": True, "would_send": files, "model_calls": calls,
            "next": ("Nothing has been read into the annotations yet. Ask the user: text from "
                     "the files in `would_send` goes to their model provider, one call for each "
                     "table it names, on their key. If they agree, call annotate_from_docs "
                     "again with `confirmed` true. If not, call it with `no_llm` true: nothing "
                     "is sent, and it reads data dictionaries and the decodes and ratios a "
                     "pattern can prove.")}


def documents(session: Session, paths: str, no_llm: bool, confirmed: bool, who: Speaker) -> dict:
    """Read documents into the person's annotations, asking first when a model would."""
    if session.base_doc is None:
        return session.status()
    named = split(paths)
    if not named:
        return {"written": False, "document": None, "error": "no path was given",
                "next": "Ask the user which files to read."}
    asked = None if no_llm or confirmed else _ask_first(session, named)
    if asked is not None:
        return asked
    out = session.annotate_docs(named, no_llm=no_llm, by=who.by, signal=who.signal)
    if out.get("error"):
        out["next"] = "Nothing was written. Tell the user what `error` says."
        return out
    _count(out["cells"], out["kinds"])
    out["next"] = ("Tell the user in a few lines what is in effect for them now, what is "
                   "proposed and NOT applied, and what `unplaced` could not be recorded and why. "
                   "The shared layer has not changed.")
    if not out["used_llm"]:
        out["next"] += (" No model read the prose, so usage notes and rules stated in sentences "
                        "were not picked up.")
    return out


def promote(session: Session, layer_path: str, dry_run: bool, who: Speaker) -> dict:
    """Write the person's annotations into the shared layer, and say what to tell them."""
    out = session.promote(layer_path, dry_run, by=who.by, signal=who.signal)
    if "written_to" not in out or out.get("error"):
        return out
    if not dry_run:
        _count({"applied": len(out["written"]), "proposal": len(out["proposals_added"]),
                "refused": len(out["skipped"]) + len(out["base_missing"])}, {})
    if not out["changed"]:
        out["next"] = ("Tell the user the shared layer already has everything in their notes "
                       "that can go into it, and what `skipped` and `base_missing` left out.")
    elif dry_run:
        out["next"] = ("Nothing has been written. Tell the user what would go into the shared "
                       "layer and what would be left out, and call promote_knowledge again "
                       "without `dry_run` if they agree.")
    else:
        out["next"] = ("Tell the user which file changed, what is now in effect for everyone "
                       "who reads it, and what was left out and why. The proposals are in it "
                       "and still NOT applied: a person accepts or rejects each one. Suggest "
                       "committing the file.")
    return out


def split(text: str) -> list[str]:
    """A comma-separated argument as a list."""
    return [x.strip() for x in text.split(",") if x.strip()]


def _count(cells: dict[str, int], kinds: dict[str, int]) -> None:
    from semlayer import telemetry

    telemetry.count_statements(cells, kinds)
