from pathlib import Path

from app.services.text_hygiene import SMALL_TALK_BULLETS, drop_stray_small_talk_bullet as f

ES = "- Por ahora solo charla informal, aún no se habló de trabajo"


def test_dropped_when_work_bullets_follow():
    t = ES + "\n\nMigración de pedidos:\n- Javier pide el export a Logística"
    assert f(t) == "Migración de pedidos:\n- Javier pide el export a Logística"


def test_kept_when_it_is_the_whole_summary():
    for b in SMALL_TALK_BULLETS:
        assert f(b) == b


def test_untouched_without_it():
    t = "Decisions:\n- Ship Friday"
    assert f(t) == t


def test_the_greetings_bullet_matches_its_served_prompt_and_the_old_one_is_gone():
    """The cleanup list and the prompts are two copies of one string per
    language. Since 2026-12-01 the prompts name the greetings line and no
    longer name the small-talk one, which stays in the list only for
    summaries already in flight."""
    import json
    from app.services.text_hygiene import GREETINGS_ONLY_BULLETS
    locs = ("", ".es", ".fr", ".ja", ".pt")
    for loc, old, new in zip(locs, SMALL_TALK_BULLETS, GREETINGS_ONLY_BULLETS, strict=True):
        sp = json.loads(Path(f"config/remote/protected-prompts{loc}.json").read_text())["summaryPrompts"]
        for mode in ("full", "delta", "consolidation"):
            assert new in sp[mode], (loc, mode)
            assert old not in sp[mode], (loc, mode)


def test_the_greetings_bullet_is_dropped_when_real_bullets_follow_and_kept_alone():
    from app.services.text_hygiene import GREETINGS_ONLY_BULLETS
    for b in GREETINGS_ONLY_BULLETS:
        assert f(b) == b
        assert f(b + "\n- Ina asks whether the app knows her voice") == "- Ina asks whether the app knows her voice"


def test_hooked_for_summary_calls():
    src = Path("app/routers/chat.py").read_text()
    assert 'call_type == "summary"' in src and "drop_stray_small_talk_bullet(response.text)" in src
