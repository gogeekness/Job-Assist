"""_add_detail_bullet's merge-the-duplicates backstop (generate_cv.py) --
catches bullets that restate the same headline fact (a shared scale figure
or named tier) even when the LLM's own "don't repeat yourself" prompt
instruction doesn't reliably hold. Modeled directly on two real cases from
job 60432 (Operational Services' "50+ servers" said twice; Mindtree's
"Tier 3" escalation said twice in the summary and a detail bullet)."""
import generate_cv as gc


def _add(detail_texts, detail_texts_raw, detail_ids, used_phrases, summary_text,
         raw, bid, score=0):
    gc._add_detail_bullet(detail_texts, detail_texts_raw, detail_ids,
                           used_phrases, summary_text, raw, raw, bid, score)


def test_notable_phrases_extracts_scale_figures_and_tiers():
    assert ("num", "50", "server") in gc._notable_phrases(
        "Developed Ansible automation for 50+ internal servers covering provisioning.")
    assert ("tier", "tier3") in gc._notable_phrases(
        "Provided Tier 3 Linux escalation support across Azure.")


def test_two_detail_bullets_sharing_a_scale_figure_keep_the_more_distinct_one():
    # Real case: Operational Services' summary never mentions "50+", so
    # this is a detail-vs-detail collision, broken by whichever bullet
    # overlaps LESS with the summary (the more distinct contribution).
    summary = ("Administered Debian and Ubuntu systems while developing Ansible "
               "automation, supporting CI/CD environments, and upgrading internal "
               "tooling for global edge infrastructure.")
    generic_restatement = ("Maintained Debian and Ubuntu servers across Operational "
                            "Services production and test environments, supporting "
                            "a 50+ server internal Linux platform.")
    distinct_detail = ("Developed Ansible automation for 50+ internal servers "
                        "covering user provisioning, package installation, system "
                        "configuration, storage, and patching.")

    detail_texts, detail_texts_raw, detail_ids = [], [], []
    used_phrases = {"_summary_": gc._notable_phrases(summary)}

    _add(detail_texts, detail_texts_raw, detail_ids, used_phrases, summary,
         generic_restatement, "generic-id")
    _add(detail_texts, detail_texts_raw, detail_ids, used_phrases, summary,
         distinct_detail, "distinct-id")

    assert len(detail_texts) == 1
    assert detail_texts_raw[0] == distinct_detail
    assert detail_ids[0][0] == "distinct-id"


def test_detail_bullet_restating_the_summarys_own_fact_is_dropped():
    # Real case: Mindtree's own summary already says "Tier 3 ... escalation",
    # and one detail bullet adds nothing but a vaguer restatement of it.
    summary = ("Provided Tier 3 Linux escalation support across Azure, working "
               "with customers and Linux vendors on complex system issues.")
    redundant_detail = ("Handled Tier 3 Linux escalations at Microsoft as part of "
                         "final support team, and so we had the hardest Linux "
                         "problems to solve.")
    distinct_detail = ("Coordinated with Red Hat, SUSE, and Canonical engineering "
                        "teams to resolve distribution specific problems that "
                        "needed vendor-level intervention.")

    detail_texts, detail_texts_raw, detail_ids = [], [], []
    used_phrases = {"_summary_": gc._notable_phrases(summary)}

    _add(detail_texts, detail_texts_raw, detail_ids, used_phrases, summary,
         redundant_detail, "redundant-id")
    _add(detail_texts, detail_texts_raw, detail_ids, used_phrases, summary,
         distinct_detail, "distinct-id")

    assert detail_texts_raw == [distinct_detail]
    assert detail_ids == [("distinct-id", 0)]


def test_distinct_bullets_with_no_shared_notable_phrase_are_both_kept():
    summary = "Administered 500+ production Linux systems across the fleet."
    a = "Built internal RPM and DEB package repositories to control package sources."
    b = "Troubleshot customer connectivity, routing, and DNS issues."

    detail_texts, detail_texts_raw, detail_ids = [], [], []
    used_phrases = {"_summary_": gc._notable_phrases(summary)}

    _add(detail_texts, detail_texts_raw, detail_ids, used_phrases, summary, a, "a-id")
    _add(detail_texts, detail_texts_raw, detail_ids, used_phrases, summary, b, "b-id")

    assert detail_texts_raw == [a, b]
