# SPDX-License-Identifier: FSL-1.1-ALv2
"""What the knowledge people add to a layer is worth, measured on questions that need it.

The published benchmark compares a raw schema with an inferred layer. It
cannot say whether what a person adds afterwards changes any answers: most of
its questions are answerable without it. This module asks only the questions
tagged `knowledge` in their CQ suite, over three versions of one layer:

- `layer`: the layer with every knowledge field taken out
- `layer+accepted`: the annotations promoted into it, and every proposal accepted
- `layer+overlay`: the annotations laid over it, unreviewed, as their author sees it

All three start from the same stripped layer, so they differ only in what was
authored. That layer is the hand-written gold: the annotations are about it,
and it costs no inference. The answers do need a model, and are replayed from
recordings like every other benchmark answer. A missing recording is counted
rather than raised, because a keyless run is how the harness is checked.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from semlayer import knowledge as k
from semlayer import overlay, review
from semlayer.cq.answer import answer_with_repair, score_answer, semantic_context
from semlayer.errors import SpecError
from semlayer.llm.provider import CassetteMiss, LLMProvider

ARMS = ("layer", "layer+accepted", "layer+overlay")


def select(questions: list[dict]) -> list[dict]:
    """The questions whose right answer depends on something a person has to say."""
    return [q for q in questions if q.get("knowledge")]


def load_questions(root: Path, fixture: str) -> list[dict]:
    """The tagged questions of a fixture: from its suite, then from its knowledge suite."""
    from semlayer.validate import load_document

    out: list[dict] = []
    for name in (fixture, f"{fixture}_knowledge"):
        path = root / "fixtures" / "cqs" / f"{name}.yaml"
        if path.exists():
            out += select(load_document(path)["cq_suite"]["questions"])
    return out


def strip_knowledge(doc: dict) -> dict:
    """A copy of the layer without table knowledge, routing, proposals or review notes.

    What the layer says about structure stays, descriptions and deprecations
    included: that is the layer the knowledge is added to.
    """
    out = copy.deepcopy(doc)
    sl = out["semantic_layer"]
    for key in ("proposals", "review_notes"):
        sl.pop(key, None)
    (sl.get("repo_knowledge") or {}).pop("routing", None)
    for t in sl["tables"]:
        t.pop("knowledge", None)
    return out


def _accept_all(doc: dict) -> None:
    """Accept every pending proposal, the way a reviewer does.

    Deprecations go last: nothing can be accepted onto a table once it is
    deprecated. A proposal that still cannot be accepted raises, because the
    arm would not be what it is called.
    """
    kinds = {p["id"]: p["kind"] for p in doc["semantic_layer"]["proposals"]}
    items = [i for i in review.collect(doc) if i.kind == "proposal"]
    items.sort(key=lambda i: kinds[str(i.ref).partition(".")[2]] == "deprecation")
    before = (review._AUTHOR, review._SIGNAL)
    review.set_author("benchmark")
    try:
        for item in items:
            review.apply(doc, item, "accept")
    finally:
        review.set_author(*before)


def accepted_layer(base: dict, annotations: dict, proposals: list[dict]) -> dict:
    """The layer once its owner has promoted the annotations and accepted every proposal.

    `proposals` are the ones the layer already carries. One of those that was
    rejected stays rejected, and so does the same claim in the annotations.
    """
    out = copy.deepcopy(base)
    out["semantic_layer"]["spec_version"] = k.SPEC_VERSION
    out["semantic_layer"]["proposals"] = copy.deepcopy(proposals)
    overlay.promote(out, annotations)
    _accept_all(out)
    return out


def build_arms(gold: dict, annotations: dict, proposals: list[dict]) -> dict[str, dict]:
    """The three layers, by arm. The arguments are not changed."""
    base = strip_knowledge(gold)
    return {"layer": base,
            "layer+accepted": accepted_layer(base, annotations, proposals),
            "layer+overlay": overlay.compose(base, annotations)[0]}


def load_arms(root: Path, fixture: str) -> dict[str, dict]:
    """The three layers for a fixture, from its gold and its annotations."""
    from semlayer.validate import load_document

    fixtures = root / "fixtures"
    held = fixtures / "annotations" / f"{fixture}.proposals.yaml"
    authored = sorted(p for p in (fixtures / "annotations").glob(f"{fixture}.*.yaml") if p != held)
    if len(authored) != 1:
        raise SpecError(f"{fixture} has {len(authored)} annotations documents; "
                        "the knowledge arms need exactly one",
                        hint="fixtures/annotations/ holds the ones there are")
    proposals = load_document(held)["proposals"] if held.exists() else []
    return build_arms(load_document(fixtures / "golds" / f"{fixture}.yaml"),
                      load_document(authored[0]), proposals)


def run_arm(llm: LLMProvider, con: Any, doc: dict, questions: list[dict]) -> dict[str, Any]:
    """Ask every question over one layer. A question with no recording is counted, not scored.

    `pass_rate` is None unless every question was scored: a rate over the
    recordings that happen to exist is a different measurement.
    """
    passed, misses = 0, 0
    fails: list[dict] = []
    for cq in questions:
        try:
            res = answer_with_repair(llm, con, semantic_context(doc, cq["question"]),
                                     cq["question"])
        except CassetteMiss:
            misses += 1
            continue
        ok, detail = score_answer(con, cq, res)
        passed += ok
        if not ok:
            fails.append({"id": cq["id"], "knowledge": cq["knowledge"], "detail": detail[:60]})
    complete = bool(questions) and not misses
    return {"passed": passed, "scored": len(questions) - misses, "cassette_miss": misses,
            "pass_rate": round(passed / len(questions), 3) if complete else None,
            "fails": fails}


def run(llm: LLMProvider, con: Any, root: Path, fixture: str) -> dict[str, Any]:
    """Run the three arms over one fixture's tagged questions."""
    questions = load_questions(root, fixture)
    arms = load_arms(root, fixture)
    return {"fixture": fixture, "n_cqs": len(questions), "model": llm.model,
            "arms": {name: run_arm(llm, con, arms[name], questions) for name in ARMS}}


def render(results: list[dict], engine_version: str) -> str:
    """The results as a markdown table, naming the release that produced them."""
    lines = [f"Release {engine_version}.", "",
             "| Fixture | CQs | Answerer | Arm | Passed/Scored | Pass rate | cassette_miss |",
             "|---|---|---|---|---|---|---|"]
    for r in results:
        for name, a in r["arms"].items():
            rate = ("not yet measured" if a["pass_rate"] is None
                    else f"{a['passed'] / r['n_cqs']:.2f}")
            lines.append(f"| {r['fixture']} | {r['n_cqs']} | {r['model']} | {name} "
                         f"| {a['passed']}/{a['scored']} | {rate} | {a['cassette_miss']} |")
    failed = [f"- {r['fixture']}, {name}: {f['id']} ({', '.join(f['knowledge'])}): {f['detail']}"
              for r in results for name, a in r["arms"].items() for f in a["fails"]]
    if failed:
        lines += ["", "Failed:", "", *failed]
    return "\n".join(lines) + "\n"
