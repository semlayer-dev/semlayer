"""The knowledge arms measure authored knowledge, and can be checked without a key.

What has to hold before anybody pays for the answers: the right questions are
selected, the three layers differ only where they should, and a run with no
recordings says so instead of failing or reporting a rate.
"""

import copy
import json
from pathlib import Path

import duckdb
import pytest

from semlayer import benchmark, overlay
from semlayer.cq import knowledge_arms as ka
from semlayer.cq.answer import semantic_context
from semlayer.errors import SpecError
from semlayer.llm.provider import CassetteMiss
from semlayer.validate import load_document, validate_document

OSS = Path(__file__).resolve().parent.parent
REVENUE = "What was total order revenue?"


@pytest.fixture(scope="module")
def questions():
    return ka.load_questions(OSS, "messy_mart")


@pytest.fixture(scope="module")
def arms():
    return ka.load_arms(OSS, "messy_mart")


def _tables(doc):
    return {t["name"]: t for t in doc["semantic_layer"]["tables"]}


# --------------------------------------------------------------- the questions --

def test_only_tagged_questions_are_selected():
    tagged = {"id": "A-1", "knowledge": ["usage_note"]}
    assert ka.select([tagged, {"id": "A-2"}, {"id": "A-3", "knowledge": []}]) == [tagged]


def test_every_kind_of_knowledge_has_a_question(questions):
    assert {kind for q in questions for kind in q["knowledge"]} == {
        "required_filter", "routing_avoid", "usage_note"}
    ids = [q["id"] for q in questions]
    assert len(ids) == len(set(ids))


def test_questions_written_for_the_arms_are_not_in_the_published_suite(questions):
    """The published table asks every question in the main suite."""
    published = load_document(OSS / "fixtures" / "cqs" / "messy_mart.yaml")
    ids = {q["id"] for q in published["cq_suite"]["questions"]}
    assert ids == {f"MM-{n}" for n in range(1, 39)}
    assert {q["id"] for q in questions} - ids


# -------------------------------------------------------------------- the arms --

def test_the_plain_layer_holds_no_authored_knowledge(arms):
    sl = arms["layer"]["semantic_layer"]
    assert not any(t.get("knowledge") for t in sl["tables"])
    assert "proposals" not in sl and "routing" not in sl["repo_knowledge"]
    # structure is not knowledge: the deprecated table is still marked
    assert _tables(arms["layer"])["ord_hdr_legacy"]["lifecycle"] == "deprecated"


def test_every_proposal_is_accepted_but_the_rejected_one(arms):
    doc = arms["layer+accepted"]
    status = {p["id"]: p["status"] for p in doc["semantic_layer"]["proposals"]}
    assert [i for i, s in status.items() if s != "accepted"] == ["p-faffee39"]
    assert status["p-faffee39"] == "rejected"
    assert validate_document(doc).errors == []


def test_the_overlay_arm_is_a_view_without_the_proposed_rule(arms):
    kn = _tables(arms["layer+overlay"])["ord_hdr"]
    assert kn["_private"]["usage_notes"] == kn["knowledge"]["usage_notes"]
    assert [f["enforcement"] for f in kn["knowledge"]["required_filters"]] == ["advisory"]


def test_the_contexts_differ_where_they_should(arms):
    plain, accepted, private = (semantic_context(arms[a], REVENUE) for a in ka.ARMS)
    rule, note = "sts_cd <> 'X'", "The fiscal year starts on February 1"
    assert "required_filter" not in plain and "  rule: " not in plain
    assert rule not in plain and note not in plain and "[private]" not in plain
    assert rule in accepted and note in accepted and "avoid mth_cust_agg" in accepted
    assert "[private]" not in accepted
    assert f"rule: [private] {note}" in private
    assert rule not in private and "avoid mth_cust_agg" not in private


def test_an_advisory_filter_is_never_rendered_as_a_required_one(arms):
    """The first paid measurement: the agent applied the analyst's advisory filter in
    12 of 14 answers because it was printed as `required_filter [advisory; ...]` under
    a SYSTEM rule that applies every required_filter. The words must differ."""
    for arm in ("layer+accepted", "layer+overlay"):
        ctx = semantic_context(arms[arm], REVENUE)
        assert "required_filter [advisory" not in ctx and "[advisory;" not in ctx
        assert "advisory_filter " in ctx and "src_sys_id <> 'LEGACY'" in ctx
        line = next(ln for ln in ctx.splitlines() if "advisory_filter" in ln)
        assert "not a required_filter" in line and "caveat" in line
    accepted = semantic_context(arms["layer+accepted"], REVENUE)
    assert "required_filter [required; amount aggregations (SUM/AVG), not counts]: sts_cd <> 'X'" in accepted


def test_the_contexts_are_deterministic(arms, questions):
    """A recording is keyed on the prompt: one that moved would never replay."""
    again = ka.load_arms(OSS, "messy_mart")
    for arm in ka.ARMS:
        for q in questions:
            assert (semantic_context(arms[arm], q["question"])
                    == semantic_context(again[arm], q["question"])), (arm, q["id"])


def test_building_the_arms_changes_none_of_its_inputs():
    gold = load_document(OSS / "fixtures" / "golds" / "messy_mart.yaml")
    alice = overlay.load(OSS / "fixtures" / "annotations" / "messy_mart.alice.yaml")
    held = load_document(OSS / "fixtures" / "annotations" / "messy_mart.proposals.yaml")
    before = copy.deepcopy((gold, alice, held))
    ka.build_arms(gold, alice, held["proposals"])
    assert (gold, alice, held) == before


def test_a_fixture_nobody_annotated_is_refused():
    with pytest.raises(SpecError, match="fan_trap has 0 annotations documents"):
        ka.load_arms(OSS, "fan_trap")


# --------------------------------------------------------------------- running --

class _Recorded:
    """Answers the questions it has SQL for, and misses on the rest."""

    model = "stub"

    def __init__(self, answers):
        self.answers = answers

    def complete(self, system, user, max_tokens=1500):
        for question, sql in self.answers.items():
            if user.endswith(f"QUESTION: {question}"):
                return json.dumps({"action": "sql", "sql": sql})
        raise CassetteMiss("no cassette")


def _cq(cid, question, sql):
    return {"id": cid, "question": question, "expected_kind": "scalar",
            "expected_sql": {"duckdb": sql}, "knowledge": ["usage_note"]}


def test_a_miss_is_counted_and_leaves_no_pass_rate(arms):
    cqs = [_cq("A-1", "one?", "SELECT 1"), _cq("A-2", "two?", "SELECT 2")]
    con = duckdb.connect(":memory:")
    some = ka.run_arm(_Recorded({"one?": "SELECT 1"}), con, arms["layer"], cqs)
    assert (some["passed"], some["scored"], some["cassette_miss"]) == (1, 1, 1)
    assert some["pass_rate"] is None
    full = ka.run_arm(_Recorded({"one?": "SELECT 1", "two?": "SELECT 3"}), con,
                      arms["layer"], cqs)
    assert full["pass_rate"] == 0.5 and full["cassette_miss"] == 0
    assert [f["id"] for f in full["fails"]] == ["A-2"]


@pytest.fixture
def keyless(monkeypatch, tmp_path):
    """No key and no recordings, whatever has been recorded since."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("SEMLAYER_LLM_CACHE", str(tmp_path / "cassettes"))


def test_a_run_without_a_key_reports_misses_and_exits_zero(keyless, capsys, questions):
    assert benchmark.main(["--arms", "knowledge", "--json"]) == 0
    (result,) = json.loads(capsys.readouterr().out)["results"]
    assert result["n_cqs"] == len(questions)
    assert list(result["arms"]) == list(ka.ARMS)
    for arm in result["arms"].values():
        assert arm["cassette_miss"] == len(questions)
        assert arm["scored"] == 0 and arm["pass_rate"] is None


def test_the_table_says_not_yet_measured(keyless, capsys):
    assert benchmark.main(["--arms", "knowledge"]) == 0
    rows = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("| messy_mart")]
    assert len(rows) == 3 and all("| not yet measured |" in r for r in rows)


def test_without_arms_the_published_ablation_runs(monkeypatch, capsys):
    ran = []
    monkeypatch.setattr(benchmark, "run_fixture", lambda f: ran.append(f))
    monkeypatch.setattr(benchmark, "render_report", lambda *a: "")
    assert benchmark.main([]) == 0 and benchmark.main(["fan_trap"]) == 0
    assert ran == ["fan_trap", "messy_mart", "tpcds_clean", "fan_trap"]
