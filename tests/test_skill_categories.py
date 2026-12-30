"""build_skill_categories' job-awareness rules (generate_cv.py): a thin
category (<3 items) only earns its place when the job description asks
for it, "Other" only shows when the job asks for one of its leftover
tags, and categories are ordered job-relevant-first then by the
candidate's own skill-prominence calibration (domain.json's
keyword_weights) rather than domain.json's fixed declaration order."""
import generate_cv as gc


def _bullets(tags):
    return [{"skill_tags": tags}]


def test_thin_category_dropped_when_job_does_not_ask_for_it(monkeypatch):
    monkeypatch.setattr(gc, "skill_categories_config",
                         lambda: [("Networking", ["routing", "firewalls", "proxy"])])
    monkeypatch.setattr(gc.cv_bank, "keyword_weights", lambda: {"routing": 4})

    bullets = _bullets(["routing"])  # only 1 real item -- thin
    cats = gc.build_skill_categories(bullets, jtext="We need a Python developer.")
    assert cats == []


def test_thin_category_kept_when_job_asks_for_it(monkeypatch):
    monkeypatch.setattr(gc, "skill_categories_config",
                         lambda: [("Networking", ["routing", "firewalls", "proxy"])])
    monkeypatch.setattr(gc.cv_bank, "keyword_weights", lambda: {"routing": 4})

    bullets = _bullets(["routing"])  # still only 1 real item
    cats = gc.build_skill_categories(bullets, jtext="Strong routing experience required.")
    assert len(cats) == 1
    assert cats[0]["skills"] == ["Routing"]


def test_category_with_three_items_shown_even_if_job_irrelevant(monkeypatch):
    monkeypatch.setattr(gc, "skill_categories_config",
                         lambda: [("Networking", ["routing", "firewalls", "proxy"])])
    monkeypatch.setattr(gc.cv_bank, "keyword_weights", lambda: {})

    bullets = _bullets(["routing", "firewalls", "proxy"])
    cats = gc.build_skill_categories(bullets, jtext="We need a Python developer.")
    assert len(cats) == 1
    assert set(cats[0]["skills"]) == {"Routing", "Firewalls", "Proxy"}


def test_other_shown_only_when_job_asks_for_a_leftover_tag(monkeypatch):
    monkeypatch.setattr(gc, "skill_categories_config", lambda: [])
    monkeypatch.setattr(gc.cv_bank, "keyword_weights", lambda: {"llm": 3, "rag": 3})
    monkeypatch.setattr(gc, "_active_lang", lambda: "en")

    bullets = _bullets(["llm", "rag"])
    not_asked = gc.build_skill_categories(bullets, jtext="We need a backend engineer.")
    assert not_asked == []

    asked = gc.build_skill_categories(bullets, jtext="Experience with LLM pipelines a plus.")
    assert len(asked) == 1
    assert asked[0]["label"] == "Other"
    assert asked[0]["skills"] == ["Llm"]


def test_categories_ordered_job_relevant_first_then_by_prominence(monkeypatch):
    monkeypatch.setattr(gc, "skill_categories_config", lambda: [
        ("Cloud", ["aws", "azure", "gcp"]),
        ("Networking", ["routing", "firewalls", "proxy"]),
        ("Scripting", ["bash", "python", "perl"]),
    ])
    monkeypatch.setattr(gc.cv_bank, "keyword_weights",
                         lambda: {"aws": 5, "routing": 9, "bash": 3})

    bullets = _bullets(["aws", "azure", "gcp", "routing", "firewalls", "proxy",
                         "bash", "python", "perl"])
    cats = gc.build_skill_categories(bullets, jtext="Must have strong routing skills.")
    assert [c["label"] for c in cats] == ["Networking", "Cloud", "Scripting"]


def test_label_restating_skill_counts_toward_minimum(monkeypatch):
    # "linux" is hidden from the printed list (it restates the label) but
    # still counts as evidence, so linux+debian+ubuntu keeps the category.
    monkeypatch.setattr(gc, "skill_categories_config",
                         lambda: [("Linux Administration", ["linux", "debian", "ubuntu"])])
    monkeypatch.setattr(gc.cv_bank, "keyword_weights", lambda: {})

    bullets = _bullets(["linux", "debian", "ubuntu"])
    cats = gc.build_skill_categories(bullets, jtext="We need a Python developer.")
    assert len(cats) == 1
    assert cats[0]["skills"] == ["Debian", "Ubuntu"]
