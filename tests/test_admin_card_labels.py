"""Each Overview and Subscriptions card says what it counts (QA round 1,
D4, D5, D6, D10, D11, D12).

The counts themselves are unchanged on purpose: what counts as paid and
whether stats-excluded accounts belong on the Subscriptions tab are the
owner's call. Until then two cards must not share a label while counting
different things, and a card that ignores the app filter must say so.
"""
from __future__ import annotations

import re

SRC = open("app/static/admin.html").read()


def _labels(src: str) -> list[str]:
    cards = re.findall(r"card\('([^']+)'", src)
    kpis = re.findall(r"\{label: '([^']+)'", src)
    return cards + kpis


def test_no_two_overview_numbers_share_a_label_while_counting_different_things():
    labels = _labels(SRC)
    # D11: callers in the window and enabled accounts were both "Active Users".
    assert "Active Users" not in labels
    assert "Users Who Called" in labels and "Enabled Accounts" in labels
    # D10: the usage-log total is named for its source, next to the table
    # whose total adds the Jev ledger.
    assert "Total Cost" not in labels and "Total AI Cost" not in labels
    assert labels.count("AI Cost (usage log)") == 1
    assert "Jev judgments are billed in their own ledger and are not in this total" in SRC


def test_tier_counts_are_not_called_paid_or_converted():
    labels = _labels(SRC)
    # D4: the funnel counts plan tiers, not charges.
    assert "Converted" not in labels and "Conversion Rate" not in labels
    assert "On a plan tier" in labels
    # D5: the Tier Mix headline is a tier sum.
    assert "`paid ${paid} of" not in SRC
    assert "Plus or Pro tier ${paid} of ${tierTotal}" in SRC
    # D6: the Subscriptions headline says it includes excluded accounts.
    assert "counts stats-excluded accounts too, unlike Overview" in SRC


def test_cards_the_app_filter_does_not_reach_say_all_apps():
    # D12: users are not split by app, so these cards say so.
    assert re.search(r"<h3>Users <span class=\"dash-note\">all apps", SRC)
    assert "<h4>Tier Mix <span class=\"dash-note\">all apps</span></h4>" in SRC
