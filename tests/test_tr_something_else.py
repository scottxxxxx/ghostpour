"""Tech Rehearsal's "Something else" rehearsal: three kinds, config only.

TR contract docs/something_else-contract.md (2026-11-18, addendum 11-19).
A person describes any conversation in their own words and gets the usual
arc. The wire carries three scenario kinds: `somethingElse` for intake and
the brief, then `somethingElseWords` or `somethingElseScored` on every
later call, chosen by a `talk_kind` key the brief returns.

Nothing in GP's code knows these names. `_apply_scenario` looks the kind up
in each config's `scenarios` map and falls back to `scenarioDefaults` when
it is absent, and that fallback is the failure this file exists for: a
missing entry does not error, it quietly serves the wrong coach. Until
this shipped the client borrowed `hardConversation`, so a landlord dispute
was being prepared as hard personal news. Every test below therefore
asserts that the resolved prompt is the Something else one and NOT the
default, because "it assembled" is true either way.
"""

from __future__ import annotations

import json
import pathlib
import re

import pytest

from app.services.prompt_assembly import _apply_scenario, assemble_prompt

DIR = pathlib.Path("config/remote/techrehearsal")
CONFIGS = {p.stem: json.loads(p.read_text()) for p in DIR.glob("*.json")}
REMOTE = {f"techrehearsal/{k}": v for k, v in CONFIGS.items()}

OPEN, WORDS, SCORED = "somethingElse", "somethingElseWords", "somethingElseScored"
ALL3 = (OPEN, WORDS, SCORED)
SETTLED = (WORDS, SCORED)

# (config, call_type, kinds the contract asks for)
MATRIX = [
    ("intake", "tr_intake", ALL3),
    ("brief-analysis", "tr_brief_analysis", ALL3),
    ("counterpart-turn", "tr_counterpart_turn", SETTLED),
    ("response-analysis", "tr_response_analysis", SETTLED),
    ("compare-reality", "tr_compare_reality", SETTLED),
    ("debrief", "tr_debrief", SETTLED),
    ("rewrite", "tr_rewrite", SETTLED),
]
CASES = [(slug, ct, kind) for slug, ct, kinds in MATRIX for kind in kinds]

# A dash used as punctuation, mid line. The model copies the punctuation it
# reads. A list bullet at the start of a line is not one.
DASH = re.compile(r"[\u2014\u2013]|\S[ \t]+-[ \t]+\S")


def _system(call_type, kind, mode=None):
    out = assemble_prompt(call_type, "X", REMOTE, prompt_mode=mode,
                          scenario_kind=kind, scenario="other")
    assert out is not None
    return out["system_prompt"]


@pytest.mark.parametrize("slug,call_type,kind", CASES)
def test_each_kind_has_its_own_entry_and_not_the_default(slug, call_type, kind):
    cfg = CONFIGS[slug]
    entry = cfg["scenarios"].get(kind)
    assert entry, f"{slug}: no scenarios entry for {kind}, it would serve scenarioDefaults"
    guidance = entry["guidance"]
    assert guidance and guidance != (cfg.get("scenarioDefaults") or {}).get("guidance")
    assert "own words" in guidance, f"{slug}/{kind}: must take the situation from the user's own words"
    sp = _system(call_type, kind)
    assert guidance in sp, f"{slug}/{kind}: the entry did not reach the assembled prompt"
    assert "{{" not in sp, f"{slug}/{kind}: an unfilled placeholder reached the prompt"


@pytest.mark.parametrize("slug,call_type,kind", CASES)
def test_the_bucket_alone_never_selects_these_prompts(slug, call_type, kind):
    """`metadata.scenario` is "other" for all three. If a config ever grew an
    "other" entry, a call with an unknown kind would land on it; today the
    kind is the only selector, which is what the client was told."""
    cfg = CONFIGS[slug]
    assert "other" not in cfg["scenarios"]
    base = cfg["systemPrompt"]
    with_kind = _apply_scenario(base, cfg, kind, "other")
    bucket_only = _apply_scenario(base, cfg, None, "other")
    assert with_kind != bucket_only


@pytest.mark.parametrize("slug,call_type,kind", CASES)
def test_no_dash_punctuation_in_what_we_wrote(slug, call_type, kind):
    entry = CONFIGS[slug]["scenarios"][kind]
    for key, text in entry.items():
        hit = DASH.search(text)
        assert not hit, f"{slug}/{kind}/{key}: dash punctuation near {text[max(0, hit.start()-30):hit.end()+30]!r}"


@pytest.mark.parametrize("kind", ALL3)
def test_the_brief_is_told_to_return_the_three_new_keys(kind):
    """The addendum: an edit re-runs the brief under the SETTLED kind, so all
    three kinds carry the keys, not only `somethingElse`."""
    sp = _system("tr_brief_analysis", kind)
    for key in ('"talk_kind"', '"title"', '"counterpart_label"'):
        assert key in sp, f"{kind}: brief prompt does not ask for {key}"
    assert '"words"' in sp and '"scored"' in sp
    # The keys are added to the existing shape, never in place of it.
    for key in ('"counterpart"', '"your_goal"', '"prep_points"'):
        assert key in sp


@pytest.mark.parametrize("kind", ("hardConversation", "payNegotiation", "pitch"))
def test_no_other_kind_is_asked_for_the_new_keys(kind):
    """The contract: present only for this kind. A negotiation brief that
    returned talk_kind would be read by nothing today and by something
    wrong tomorrow."""
    assert "talk_kind" not in _system("tr_brief_analysis", kind)


@pytest.mark.parametrize("kind", ALL3)
def test_intake_opens_wide_and_assumes_nothing(kind):
    sp = _system("tr_intake", kind)
    assert "what they are rehearsing for, in their own words" in sp
    assert "Assume nothing about the situation" in sp
    assert "emotionally hard personal conversation" not in sp, \
        f"{kind}: intake fell back to the personal default"


@pytest.mark.parametrize("kind", SETTLED)
def test_the_counterpart_is_the_person_described_never_user_or_coach(kind):
    sp = _system("tr_counterpart_turn", kind)
    assert "You are never the user and never a coach" in sp
    assert "THE BRIEF is your only source for who you are" in sp
    assert "RECEIVING the news" not in sp, f"{kind}: counterpart fell back to hard news"


def test_the_two_counterparts_differ_on_whether_there_is_something_to_win():
    words = CONFIGS["counterpart-turn"]["scenarios"][WORDS]["guidance"]
    scored = CONFIGS["counterpart-turn"]["scenarios"][SCORED]["guidance"]
    assert "hold your position" in scored and "hold your position" not in words
    assert "not a win" in words and "not a win" not in scored


@pytest.mark.parametrize("mode", ("ConversationPracticeScore", "LiveRoundScore"))
def test_scored_is_graded_on_five_outcome_dimensions(mode):
    sp = _system("tr_response_analysis", SCORED, mode=mode)
    for name in ("Clarity", "Listening", "Handling pushback", "Composure", "Moving to the ask"):
        assert f'"{name}"' in sp
    assert '"Empathy"' not in sp and '"Anchoring"' not in sp
    assert "goal in the brief" in sp


@pytest.mark.parametrize("mode", ("ConversationPracticeScore", "LiveRoundScore"))
def test_words_is_graded_in_the_personal_style_without_a_stock_scenario(mode):
    sp = _system("tr_response_analysis", WORDS, mode=mode)
    for name in ("Clarity", "Empathy", "Composure", "Honesty", "Judgment"):
        assert f'"{name}"' in sp
    assert '"Handling pushback"' not in sp
    assert "STAR arc" not in sp, "words kind fell back to the interview anchors"


@pytest.mark.parametrize("kind", SETTLED)
def test_practice_and_live_share_a_rubric_within_a_kind(kind):
    """Same property test_scenario_dimensions protects for the older kinds:
    a rehearsal and the real round are graded on one block."""
    entry = CONFIGS["response-analysis"]["scenarios"][kind]
    for mode in ("ConversationPracticeScore", "LiveRoundScore"):
        sp = _system("tr_response_analysis", kind, mode=mode)
        assert entry["dimensions"] in sp and entry["rating_anchors"] in sp


@pytest.mark.parametrize("call_type", ("tr_compare_reality", "tr_debrief", "tr_rewrite"))
def test_words_coaching_bans_rating_words_and_scored_does_not(call_type):
    words = _system(call_type, WORDS)
    scored = _system(call_type, SCORED)
    assert "no scores" in words and "rating words" in words
    assert "rating words" not in scored
    assert "outcome the user is trying to get" in scored
    for sp in (words, scored):
        assert "never against a generic idea of this kind of conversation" in sp
