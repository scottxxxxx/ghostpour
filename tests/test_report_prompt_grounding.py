"""The report prompt's grounding rules and sentiment field order.

Meeting 0042B2E6 (2026-12-09): the report merged two people into one title,
made a separate app a form inside Shoulder Surf, gave one person's complaint
to two, turned development spend into product cost, filed side chatter as
open questions, and wrote label "Enthusiastic and energized" beside category
"informational". The label came first in the schema, so the model wrote it
before choosing the category it is meant to phrase.
"""
from app.services.meeting_report import REPORT_SYSTEM_PROMPT, REPORT_USER_TEMPLATE


def _sentiment_block():
    i = REPORT_USER_TEMPLATE.index('"sentiment": {{')
    return REPORT_USER_TEMPLATE[i:REPORT_USER_TEMPLATE.index('"arc": [', i)]


def test_category_is_chosen_before_the_label_and_detail_that_phrase_it():
    b = _sentiment_block()
    assert b.index('"category":') < b.index('"label":') < b.index('"detail":')
    assert b.index('"category_evidence":') < b.index('"label":')


def test_the_grounding_rules_are_in_the_prompt():
    for carrier in (
        "People keep only what the transcript gives them.",
        "A line labeled Multiple or Speaker N does not tell you who spoke it.",
        "Keep separate things separate.",
        "State consequences only as the speakers stated them.",
        "Report what this meeting was about.",
        "is still written by name everywhere",
        "Never write \"You\" or \"Your\" for the app owner",
    ):
        assert carrier in REPORT_SYSTEM_PROMPT, carrier


def test_the_new_rules_carry_no_dashes():
    assert "—" not in REPORT_SYSTEM_PROMPT and "–" not in REPORT_SYSTEM_PROMPT
