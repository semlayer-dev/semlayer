"""The handler that decides whether a cassette miss is an absence or a defect.

It is load-bearing: for the whole of this change the ablation gate -- the
headline CQ pass-rate, and the kill-criterion gate for the ontology -- was
skipping on a moved prompt while CI showed green. The old handler was
`except CassetteMiss: pytest.skip(str(e))`, which cannot distinguish "there is
nothing to replay" from "the recording no longer matches the prompt". Only the
first is an absence. These tests pin that distinction, because the failure it
prevents is invisible by construction: it shows up as a passing build.
"""

from __future__ import annotations

import pytest

from semlayer.llm.provider import CassetteMiss


def test_nothing_to_replay_is_an_absence_and_skips(cassette_miss, tmp_path):
    """A fresh clone with no cassettes and no key has genuinely nothing to run."""
    with pytest.raises(pytest.skip.Exception) as got:
        cassette_miss(CassetteMiss("no cassette for this prompt"), cassette_dir=tmp_path)
    assert "no cassettes to replay" in str(got.value)


def test_recordings_present_but_prompt_missing_is_a_failure(cassette_miss, tmp_path):
    """The case that was passing silently: the suite is recorded, this prompt is not."""
    (tmp_path / "deadbeef.json").write_text("{}")
    with pytest.raises(AssertionError) as got:
        cassette_miss(CassetteMiss("no cassette for this prompt (key=abc.json)"),
                      cassette_dir=tmp_path)
    msg = str(got.value)
    assert "moved the prompt" in msg
    assert "key=abc.json" in msg, "the failure must name the key, so it can be re-recorded"
    assert "name every model" in msg, "re-recording on the default command leaves Sonnet stale"


def test_a_skip_is_not_how_a_moved_prompt_reports(cassette_miss, tmp_path):
    """Guard the regression directly: with recordings present, never skip."""
    (tmp_path / "deadbeef.json").write_text("{}")
    with pytest.raises(BaseException) as got:
        cassette_miss(CassetteMiss("moved"), cassette_dir=tmp_path)
    assert not isinstance(got.value, pytest.skip.Exception), \
        "a moved prompt must not reach CI as a skip; that is the whole defect"
