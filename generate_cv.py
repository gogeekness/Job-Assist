#!/usr/bin/env python3
"""
Generate a tailored CV (.tex + compiled PDF) for one job, using only real
bullet-bank content -- never invented skills or experience.

Usage:
    python3 generate_cv.py <job_id>

Output: cv.tex and cv.pdf in the active profile's generated_cvs/<company>_<title>_<id>/,
plus a cover_letter.txt/.tex/.pdf in its generated_cover_letters/ (the letter is
rendered through the profile's own cover_letter.tex.jinja; see
render_cover_letter_tex).
"""

import json
import profile as profile_mod
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from string import Template

import jinja2
from langfuse import get_client, observe

import cv_bank
import db

BASE = Path(__file__).parent


def _load_prompt(name: str) -> Template:
    return Template((profile_mod.prompts_dir() / f"{name}.txt").read_text(encoding="utf-8"))


def _load_cover_letter_examples() -> str:
    """Real past cover letters (profile_mod.cover_letter_examples_dir(), one
    letter's body per .txt file) the candidate actually wrote -- fed into
    generate_cover_letter()'s prompt as voice/style reference so a new
    letter reads like something he'd actually write, not a generic
    structural fill-in. Empty string for a profile with none."""
    d = profile_mod.cover_letter_examples_dir()
    if not d.is_dir():
        return ""
    letters = []
    for p in sorted(d.glob("*.txt")):
        text = p.read_text(encoding="utf-8").strip()
        if text:
            letters.append(text)
    return "\n\n---\n\n".join(letters)


def _load_identity_theme() -> str:
    """See profile_mod.identity_theme_path()'s docstring -- a few sentences
    of real, fixed self-description fed to the cover-letter prompt as
    material for a job-matched opening claim. Empty string for a profile
    without one."""
    p = profile_mod.identity_theme_path()
    if not p.exists():
        return ""
    return p.read_text(encoding="utf-8").strip()


def _active_lang() -> str:
    """Which fixed-text locale (SECTION_LABELS/LANGUAGE_NAMES and the
    cover letter's fallback sentences) to use -- a property of the active profile, not a per-call
    choice. Defaults to English for a profile that hasn't set it, or in
    legacy (no active profile) mode."""
    return profile_mod.load_config().get("lang", "en")

def position_key(employer: str, position_title: str) -> str:
    """Stable identifier for a position, independent of language or date
    corrections -- Employer/Job Title text is identical across a profile's
    EN/DE bullet banks (unlike the Period string, which isn't: German
    month abbreviations differ for May/Oct/Dec). Used to key
    position_bullet_targets/pinned_bullets in domain.json."""
    return f"{employer}|||{position_title}"


def position_bullet_targets() -> dict:
    """The active profile's own per-position detail-bullet-count targets
    (domain.json's "position_bullet_targets", keyed by position_key) --
    matches the density of that profile owner's real saved/reference CVs,
    rather than an algorithmic relevance-rank taper. Relevance scoring
    still decides WHICH bullets fill this budget (see
    _rank_bullets_with_fallback), just not HOW MANY. A profile without
    any configured just gets DEFAULT_BULLET_TARGET everywhere -- a
    reasonable, field-agnostic starting point, not Richard's own tuning."""
    return profile_mod.load_domain_config().get("position_bullet_targets", {})


def priority_tiers() -> dict:
    """The active profile's own {tier_name: guidance_sentence} map
    (domain.json's "priority_tiers") -- lets the profile owner state their
    own calibration of which positions matter more than a pure
    recency/keyword-match score would suggest (e.g. "this older role is a
    reliably strong fit, don't bury it just because it's not the most
    recent"), and have that reach the LLM's placement prompt directly
    instead of being re-derived from scratch per job. A position's own
    tier is looked up via its position_bullet_targets() entry's
    "priority_tier" key; see llm_recommend_bullets."""
    return profile_mod.load_domain_config().get("priority_tiers", {})


GENERATION_BALANCE_DEFAULT = 5  # 0-10 dial, same scale as job llm_score -- see generation_mode()


def generation_mode() -> str:
    """Where the active profile's own 0-10 "rule-based <-> LLM-led" dial
    (config.json's "generation_balance") currently sits, collapsed to one
    of three real behaviors -- there are only three distinct code paths
    for this, not ten, so values within a band behave identically:
      "rule"   (0-2): llm_recommend_bullets() skips the LLM call entirely
                -- pure position_bullet_targets/earlier_threshold/keyword-
                score placement, deterministic and model-independent.
      "hybrid" (3-7, default): today's behavior -- the LLM drives
                placement/bullet selection, and build_position_groups's
                safety nets (priority-tier override, empty-picks fallback,
                hard max cap) stay on.
      "llm"    (8-10): LLM placement is trusted fully -- the priority-tier
                safety-net override is disabled, for a profile owner who
                trusts their backend and wants more per-job variety even
                against strong keyword evidence.
    Deliberately scoped to placement/bullet-selection only (the one part
    of generation with a real rule-based equivalent) -- generate_intro/
    generate_cover_letter have no rule-based alternative to dial toward,
    so they're unaffected and keep following llm_backend/"stub" as before."""
    try:
        val = int(profile_mod.load_config().get("generation_balance", GENERATION_BALANCE_DEFAULT))
    except (TypeError, ValueError):
        val = GENERATION_BALANCE_DEFAULT
    if val <= 2:
        return "rule"
    if val >= 8:
        return "llm"
    return "hybrid"


DEFAULT_BULLET_TARGET = {"min": 1, "max": 2}  # fallback for any position with no configured target
# Single-column style ("Earlier" list vs a full entry): a position's own
# best keyword match_score against THIS job's text decides its placement,
# not a fixed per-position property -- e.g. YOC is normally too thin to
# earn a full entry, but should get one when a job actually calls for
# Ansible; Excelgens/Intel swing the same way depending on the job. See
# render_tex_single's full_groups/earlier_groups split in generate_for_job.
# Every CSV bullet with ANY keyword overlap already gets a flat +6 boost in
# cv_bank.score_bullets, so even one generic, near-universal keyword (e.g.
# "linux", which appears in almost every position's bullets) alone clears a
# low bar -- 16 requires either one genuinely strong/specific keyword or
# more than one real match, not just incidental overlap.
EARLIER_SCORE_THRESHOLD = 16
EARLIER_PROTECTED_RECENT_COUNT = 1  # the N most recent positions are always a full entry, regardless of score -- just the current role; short-tenure recent roles (e.g. Excelgens) still go through normal scoring
WEAK_DROP_CAP = 6  # single-bullet drops tried before falling back to blunter levers
MAX_FIT_ITERATIONS = 13  # WEAK_DROP_CAP(6) + trim_level(0-5, 6) + drop_droppable(1) + headroom

# Section headers, per active profile's language (_active_lang) --
# everything else on the page (bullet text, intro, cover letter) already
# comes from that profile's own bullet bank and language-aware prompts.
SECTION_LABELS = {
    "en": {"details": "Details:", "nationality": "Nationality:", "links": "Links:",
           "skills": "Skills:", "education": "Education:", "certificates": "Certificates:",
           "languages": "Languages:", "profile": "Profile", "experience": "Experience",
           "earlier": "Earlier", "current_project": "Current Project",
           "current_projects": "Current Projects"},
    "de": {"details": "Kontakt:", "nationality": "Staatsangehörigkeit:", "links": "Links:",
           "skills": "Kenntnisse:", "education": "Ausbildung:", "certificates": "Zertifikate:",
           "languages": "Sprachen:", "profile": "Profil", "experience": "Erfahrung",
           "earlier": "Frühere Positionen", "current_project": "Aktuelles Projekt",
           "current_projects": "Aktuelle Projekte"},
}

# A profile can pin a specific bullet into the CV whenever the job
# posting mentions certain keywords, regardless of normal scoring -- for
# a standout achievement that's easy to under-rank by keyword overlap
# alone (Richard's own domain.json uses this for an HPC cluster detail
# bullet that only matters for HPC-flavored postings). Config-driven and
# empty by default -- no field-specific assumption baked into code.
def pinned_bullets() -> list:
    return profile_mod.load_domain_config().get("pinned_bullets", [])


def skill_categories_config() -> list:
    """The active profile's own CV "Skills" section groupings
    (domain.json's "skill_categories": [{label, keywords}, ...]) -- empty
    for a profile that hasn't configured any, in which case the Skills
    section simply has nothing to show (see build_skill_categories)."""
    return [(c["label"], c["keywords"]) for c in profile_mod.load_domain_config().get("skill_categories", [])]


# Decorative list-marker glyphs some of the source .odt files use (►, □, ∆,
# bullets, arrows, dingbats) -- pdfTeX can't render these without extra
# Unicode setup, and they're redundant with LaTeX's own \item marker anyway.
# Also covers the actual emoji block (U+1F000-U+1FFFF) -- real scraped job
# postings put these straight in the title/company text (e.g. a literal
# "🌄" in "...Hybrid in Freiburg🌄"), and plain pdflatex fatal-errors on
# them ("Unicode character ... not set up for use with LaTeX") same as any
# other glyph here, just from external job data instead of the bullet bank.
_DECORATIVE_GLYPH_RE = re.compile(
    "[←-⇿∀-⋿⌀-⏿─-◿☀-➿\U0001F000-\U0001FFFF]+\\s*"
)

# Job postings (esp. German-market ones) commonly append a gender-neutral
# disclaimer to the title -- "(m/w/d)", "(f/m/d)", "(all genders)" -- which
# is a legal/HR formality about the posting, not part of the job title
# itself, and reads oddly stitched onto a CV header.
_GENDER_MARKER_RE = re.compile(
    r"\(\s*[mwfdx]\s*(?:/\s*[mwfdx]\s*){1,3}\)|\(\s*all\s+genders?\s*\)",
    re.IGNORECASE,
)


def strip_gender_marker(text: str) -> str:
    if not text:
        return text
    return re.sub(r"\s{2,}", " ", _GENDER_MARKER_RE.sub("", text)).strip()


# Invisible format characters (zero-width space/joiners, BOM, soft hyphen,
# bidi marks) are not defined for pdflatex's utf8 input and abort the
# build; the thin/narrow/figure spaces degrade to a plain space.
_INVISIBLE_CHARS_RE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff\u00ad]")
_ODD_SPACES_RE = re.compile("[\u2002-\u200a\u202f\u205f\u3000\u00a0]")


def latex_escape(text: str) -> str:
    if not text:
        return ""
    text = _INVISIBLE_CHARS_RE.sub("", text)
    text = _ODD_SPACES_RE.sub(" ", text)
    text = _DECORATIVE_GLYPH_RE.sub("", text).strip()
    replacements = {
        "\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$",
        "#": r"\#", "_": r"\_", "{": r"\{", "}": r"\}",
        "~": r"\textasciitilde{}", "^": r"\textasciicircum{}",
    }
    pattern = re.compile("|".join(re.escape(k) for k in replacements))
    return pattern.sub(lambda m: replacements[m.group()], text)


def latex_escape_url(url: str) -> str:
    """Minimal escaping for \\href{} URL arguments -- unlike body text,
    a URL shouldn't get the full latex_escape() treatment (that would
    corrupt the URL itself), but '%' and '#' are dangerous at the raw
    TeX-parsing level even inside a macro argument and will otherwise
    break compilation (or silently swallow the rest of the line)."""
    if not url:
        return ""
    return url.replace("%", r"\%").replace("#", r"\#")


# ":" in a profile text field (school, degree, ...) is a manual line-break
# marker for the narrow sidebar column -- e.g. "Bachelor's Degree: Computer
# Science" prints as two lines, colon dropped. Applied AFTER latex_escape()
# so this inserts a real LaTeX line break (\\), not raw data -- a literal
# "\\" typed into the source JSON would just get escaped back into visible
# \textbackslash{} text like everything else.
def _colon_break(escaped_text: str) -> str:
    if ":" not in escaped_text:
        return escaped_text
    before, after = escaped_text.split(":", 1)
    return f"{before.strip()} \\\\ {after.strip()}"


def get_job(job_id: int) -> dict:
    conn = db.connect_db()
    row = conn.execute("SELECT * FROM jobs_full WHERE id=?", (job_id,)).fetchone()
    conn.close()
    if not row:
        raise ValueError(f"job {job_id} not found")
    return dict(row)


def job_text(job: dict) -> str:
    return " ".join(filter(None, [
        job.get("title"), job.get("description"), job.get("keywords_raw"),
    ]))


def pick_variant_text(bullet: dict, jtext: str) -> str:
    """Picks a bullet's best phrasing angle for this job. Language-agnostic
    by construction: each bullet's variants come from exactly one
    language's CSV (bullet_bank_<lang>.csv, never merged -- see
    cv_bank.load_csv_bullets), so whichever language's text is in
    `variants` is what a CV in that language uses; no en/de branching
    needed here."""
    lower = jtext.lower()
    if "site reliability" in lower or " sre" in lower:
        label_priority = ["Ops / SRE", "DevOps", "Linux Admin", "Base"]
    elif "devops" in lower:
        label_priority = ["DevOps", "Linux Admin", "Ops / SRE", "Base"]
    else:
        label_priority = ["Linux Admin", "DevOps", "Ops / SRE", "Base"]

    by_label = {v["label"]: v["text"] for v in bullet["variants"]}
    base_text = by_label.get("Base")

    chosen = None
    for label in label_priority:
        if label in by_label:
            chosen = by_label[label]
            break
    if chosen is None and by_label:
        chosen = next(iter(by_label.values()))
    if chosen is None:
        return ""

    # No real alternative -- if the picked phrasing-variant is the same
    # content as Base (never differentiated, or simply the same text),
    # prefer showing Base rather than a redundant differently-labeled copy.
    if base_text and chosen.strip().lower() == base_text.strip().lower():
        return base_text
    return chosen


def _rank_bullets_with_fallback(bullets: list, jtext: str) -> list:
    """Like cv_bank.score_bullets(), but never drops a bullet just
    because it scores 0 keyword overlap with this specific job -- within
    one position's own (small) bullet set, a zero-scoring bullet is still
    real content that should fill the detail-bullet budget when nothing
    more relevant is available, ranked after anything that does match."""
    lower = (jtext or "").lower()
    kw_weights = cv_bank.keyword_weights()
    scored = []
    for b in bullets:
        hay = " ".join([
            b.get("category", ""), " ".join(b.get("skill_tags", [])),
            b.get("jd_keyword_notes", ""), cv_bank.bullet_text(b),
        ]).lower()
        s = sum(kw_weights.get(kw, 3) for kw in kw_weights if cv_bank._kw_in_text(kw, hay) and cv_bank._kw_in_text(kw, lower))
        scored.append({**b, "match_score": s})
    scored.sort(key=lambda b: (
        -b["match_score"],
        -b.get("rating", {}).get("strength", 0),
        -b.get("rating", {}).get("wording", 0),
    ))
    return scored


def _position_recency_tenure_hint(period: str) -> str:
    """Best-effort recency/tenure gloss for the LLM prompt, computed from
    the CSV's free-text period string ('2025–present', '2023–2024',
    '2018') -- gives the model concrete numbers instead of making it infer
    "how recent" / "how short" from the raw string itself."""
    if not period:
        return ""
    years = [int(y) for y in re.findall(r"\d{4}", period)]
    if not years:
        return ""
    is_present = "present" in period.lower()
    now = datetime.now().year
    end_year = now if is_present else years[-1]
    start_year = years[0]
    age = max(now - end_year, 0)
    tenure = max(end_year - start_year, 0) if len(years) > 1 else 0
    recency = "current position" if is_present else (
        f"ended {age} year{'s' if age != 1 else ''} ago" if age else "ended this year")
    tenure_str = f"~{tenure} year{'s' if tenure != 1 else ''} tenure" if tenure else "under 1 year tenure"
    return f"{recency}, {tenure_str}"


def llm_recommend_bullets(job: dict, timeline: list, on_progress=None):
    """Ask the LLM to pick which real bullets go into the CV for this
    specific job, AND how to place each position (full entry vs. the
    compact "Earlier" list) -- the target density Richard described
    (recent/relevant roles get more detail, minor roles get just a
    summary) is passed as guidance, not a hard rule, so the LLM can use
    judgment per job rather than a rigid per-employer count. Returns
    {period: {...}} or None on the stub backend / any failure / the
    "rule" generation_mode(), in which case the caller falls back to the
    algorithmic position_bullet_targets()/EARLIER_SCORE_THRESHOLD system
    below."""
    if profile_mod.llm_config()["llm_backend"] == "stub" or generation_mode() == "rule":
        return None

    bullet_targets = position_bullet_targets()
    tier_guidance = priority_tiers()
    blocks = []
    for pos in timeline:
        hint = _position_recency_tenure_hint(pos["period"])
        header = f"Position: {pos['employer']} — {pos['position_title']} ({pos['period']})"
        if hint:
            header += f"  [{hint}]"
        target = bullet_targets.get(position_key(pos["employer"], pos["position_title"]), {})
        # Human-supplied calibration, not re-derived from recency/keywords --
        # e.g. an older role the profile owner considers a reliably strong
        # fit shouldn't get bumped to "earlier" just for being older. A
        # per-position "priority_note" overrides the tier's generic
        # sentence when this position needs its own nuance.
        note = target.get("priority_note") or tier_guidance.get(target.get("priority_tier"))
        if note:
            header += f"\n  Priority guidance: {note}"
        lines = [header]
        for b in pos["bullets"]:
            # Surface the bullet bank's own Category/Anchor metadata --
            # without it the LLM was judging relevance from bullet prose
            # alone, blind to the structured signal Richard already put
            # in the CSV. ★ marks the position's single always-include
            # bullet (see cv_bank.py's "anchor" field).
            tag = f" ({b['category']})" if b.get("category") else ""
            anchor_mark = " ★" if b.get("anchor") else ""
            lines.append(f"  [{b['id']}]{anchor_mark}{tag} {cv_bank.bullet_text(b)}")
        blocks.append("\n".join(lines))

    prompt = _load_prompt("generate_cv").safe_substitute(
        title=job.get("title"), company=job.get("company"),
        description=(job.get("description") or "")[:1500],
        blocks="\n".join("---\n" + b for b in blocks),
    )

    try:
        raw = _call_llm(prompt, max_tokens=1500, on_progress=on_progress)
        raw = re.sub(r"^```[a-z]*\n?", "", raw.strip())
        raw = re.sub(r"\n?```$", "", raw)
        data = json.loads(raw)
        return {p["period"]: p for p in data.get("positions", []) if p.get("period")}
    except Exception:
        return None


# generate_cv.txt asks the LLM not to pick two bullets that restate the same
# headline fact -- a soft ask it doesn't reliably follow (esp. a smaller
# local model on an already-long prompt), so this is the deterministic
# backstop. Generic text similarity (cv_bank.SIMILARITY_THRESHOLD and
# friends) is too noisy for this: every detail bullet shares SOME
# vocabulary with its own position's summary line, so a blanket
# similarity-to-summary threshold flags as many genuinely distinct
# bullets as genuinely redundant ones (checked against the real bullet
# bank). What the real duplicates had in common instead was a shared
# RARE, concrete marker -- the same scale figure ("50+ servers" said
# twice) or the same named tier ("Tier 3" said twice) -- which is a much
# higher-precision signal than overall wording overlap.
#
# German nouns compound without a space ("Produktionssystemen" has no word
# boundary before "system") and this profile's German bullets write tiers
# hyphenated ("Tier-3-Linux...") rather than spaced -- both silently defeated
# the original English/spaced-only patterns below, so German near-duplicates
# (e.g. the same "500" headline repeated in a position's summary and detail
# line) went undetected while the identical English bullets were caught
# fine. The noun group now also accepts a few German stems and tolerates a
# compound prefix glued directly in front of the stem; the trailing
# boundary is `\w*` instead of `s?\b` to swallow German case/plural endings
# ("systeme", "systemen", "server" unchanged). _NOTABLE_PERCENT_RE is a
# separate, narrower marker: a bare percentage ("30%") is as much a
# repeatable headline fact as a scale figure, even with no noun nearby (the
# Operational Services Ansible/Bash bullets both close on "... 30%
# reduziert" about different things, which reads as repetitive regardless).
_NOTABLE_NUM_RE = re.compile(
    r"\b(\d[\d.,]*)\+?\s*(?:[a-zäöüß]+[\s-]+){0,4}?"
    r"[a-zäöüß]*?"
    r"(server|system|f[aä]ll|cluster|knoten|maschine|eskalation|endpunkt|band|vm|deployment|"
    r"case|problem|node|machine|escalation|endpoint|tape)\w*",
    re.I,
)
_NOTABLE_TIER_RE = re.compile(r"\btier[\s-]*\d+\b", re.I)
_NOTABLE_PERCENT_RE = re.compile(r"\b(\d+)\s?%")

_OVERLAP_STOPWORDS = frozenset(
    "a an the and or of to for with on in at as by is are was were be been being "
    "this that these those i we you he she it they my our your their his her its "
    "so very really also just".split()
)
_OVERLAP_WORD_RE = re.compile(r"[a-z0-9+]+")


def _notable_phrases(text: str) -> set:
    """Rare, concrete 'headline fact' markers (a scale figure or a named
    tier) found in one bullet's actual rendered text -- see the module
    note above _NOTABLE_NUM_RE for why this, not generic similarity."""
    low = (text or "").lower()
    found = set()
    for m in _NOTABLE_NUM_RE.finditer(low):
        found.add(("num", m.group(1), m.group(2)))
    for m in _NOTABLE_TIER_RE.finditer(low):
        found.add(("tier", m.group(0).replace(" ", "").replace("-", "")))
    for m in _NOTABLE_PERCENT_RE.finditer(low):
        found.add(("pct", m.group(1)))
    return found


def _word_overlap(a: str, b: str) -> float:
    """Jaccard similarity on significant words -- only used to break a
    tie between two bullets that already share a _notable_phrases hit,
    never as the dedup trigger itself (see the note above that function)."""
    wa = {w for w in _OVERLAP_WORD_RE.findall((a or "").lower())
          if w not in _OVERLAP_STOPWORDS and len(w) > 1}
    wb = {w for w in _OVERLAP_WORD_RE.findall((b or "").lower())
          if w not in _OVERLAP_STOPWORDS and len(w) > 1}
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def _add_detail_bullet(detail_texts: list, detail_texts_raw: list, detail_ids: list,
                        used_phrases: dict, summary_text: str,
                        text: str, raw: str, bid: str, score) -> None:
    """Appends (text, raw, (bid, score)) to the three parallel lists --
    unless this candidate's _notable_phrases already belong to the
    position's own summary line or to an already-kept detail bullet, in
    which case it's a restatement of an already-shown fact and gets
    merged instead of repeated:
      - shared with the SUMMARY: the summary is always shown and never
        dropped, so the candidate is simply skipped (the caller's loop
        moves on to the next-ranked bullet, so the budget still fills
        from a bullet that adds something new).
      - shared with an already-kept DETAIL bullet: keep whichever of the
        two overlaps LESS with the summary (see _word_overlap) -- the
        more distinct, less-redundant pick -- replacing the kept one in
        place if the new candidate wins, otherwise skipping the new one.
    `used_phrases` is the caller's per-position tracking dict (keyed by
    "_summary_" for the seeded summary entry, else by the detail bullet's
    index in `detail_texts` at the time its phrases were recorded) --
    callers must seed it with `{"_summary_": _notable_phrases(summary_text)}`
    before the first call for a given position."""
    phrases = _notable_phrases(raw)
    if phrases:
        if phrases & used_phrases.get("_summary_", set()):
            return
        for idx, existing_phrases in list(used_phrases.items()):
            if idx == "_summary_" or not (phrases & existing_phrases):
                continue
            existing_raw = detail_texts_raw[idx]
            if _word_overlap(raw, summary_text) < _word_overlap(existing_raw, summary_text):
                detail_texts[idx] = text
                detail_texts_raw[idx] = raw
                detail_ids[idx] = (bid, score)
                used_phrases[idx] = phrases
            return
    detail_texts.append(text)
    detail_texts_raw.append(raw)
    detail_ids.append((bid, score))
    used_phrases[len(detail_texts) - 1] = phrases


def build_position_groups(job: dict, jtext: str, trim_level: int = 0, drop_droppable: bool = False,
                           llm_recommendation: dict = None, llm_placement: dict = None,
                           excluded_ids: set = None, bullets: list = None,
                           unguarded_periods: set = None):
    """Every real position from the CSV career timeline, in chronological
    order (most recent first) -- not filtered down to whichever employers
    happen to score well against this job. Each position always shows its
    one-line summary. Detail-bullet selection prefers `llm_recommendation`
    (see llm_recommend_bullets) when given; otherwise falls back to a
    fixed (min, max) target per position (position_bullet_targets()),
    matching the density of Richard's own saved CVs. `trim_level` and
    `drop_droppable` only apply to the fallback path (the shrink-to-fit
    retry loop degrades to it if the LLM's first pass doesn't fit).

    `llm_placement` (period -> "full"/"earlier") is deliberately a
    SEPARATE parameter from `llm_recommendation`, and the caller keeps
    passing it on every fit-retry attempt even once it stops passing
    `llm_recommendation` (see generate_for_job): which position gets a
    full entry vs. a one-line "Earlier" mention is a bigger, more
    considered call than which bullets fill it, so an overflowing page
    should degrade to the algorithmic budget system for bullet counts
    without also throwing out the LLM's placement reasoning.

    `unguarded_periods` switches off the anchor/core priority-tier
    guardrail for those positions, so the LLM's "earlier" call stands.
    The fit loop's last lever: it adds the oldest guardrail-kept
    position here when nothing else gets the CV down to 2 pages. Each
    group's "guardrail_kept" flag says which positions are candidates.

    `bullets` should be the active profile's store (cv_bank.build_bullet_store())
    -- defaults to loading it fresh if not given, so this stays usable for
    any caller that doesn't already have a store handy."""
    timeline = cv_bank.build_position_timeline(bullets)
    bullet_targets = position_bullet_targets()  # resolved once, not once per position
    bullet_pins = pinned_bullets()
    mode = generation_mode()  # resolved once -- see its docstring for the "rule"/"hybrid"/"llm" bands

    # relevance rank per position = best keyword match among its own bullets
    # (used for intro generation, and by the fallback path to pick WHICH
    # bullets fill its fixed budget)
    scored_positions = []
    for pos in timeline:
        best_score = 0
        for b in pos["bullets"]:
            s = cv_bank.score_bullets(jtext, [b])
            if s:
                best_score = max(best_score, s[0]["match_score"])
        scored_positions.append((pos, best_score))
    scored_positions.sort(key=lambda t: -t[1])
    rank_by_position = {
        (pos["employer"], pos["position_title"], pos["period"]): rank
        for rank, (pos, _score) in enumerate(scored_positions)
    }
    score_by_position = {
        (pos["employer"], pos["position_title"], pos["period"]): score
        for pos, score in scored_positions
    }

    groups = []
    for chron_idx, pos in enumerate(timeline):  # chronological order, most recent first
        pos_key = (pos["employer"], pos["position_title"], pos["period"])
        rank = rank_by_position[pos_key]
        pos_score = score_by_position[pos_key]
        bullets_by_id = {b["id"]: b for b in pos["bullets"]}
        rec = llm_recommendation.get(pos["period"]) if llm_recommendation else None
        excluded = excluded_ids or set()
        target = bullet_targets.get(position_key(pos["employer"], pos["position_title"]), DEFAULT_BULLET_TARGET)

        if rec is not None:
            summary_bullet = bullets_by_id.get(rec.get("summary_bullet_id")) or \
                bullets_by_id.get(pos["summary_bullet_id"])
            summary_text = cv_bank.bullet_text(summary_bullet) if summary_bullet else pos["summary_text"]
            detail_texts, detail_texts_raw, detail_ids = [], [], []
            used_phrases = {"_summary_": _notable_phrases(summary_text)}
            for bid in rec.get("detail_bullet_ids", []):
                # target["max"] is a hard ceiling, not just prompt guidance
                # the LLM might overshoot -- stop taking picks once hit,
                # same as the algorithmic fallback path below always did.
                if len(detail_texts) >= target["max"]:
                    break
                b = bullets_by_id.get(bid)  # never invent -- skip any ID the LLM hallucinated
                if not b or b is summary_bullet or bid in excluded:
                    continue
                raw = pick_variant_text(b, jtext)
                text = latex_escape(raw)
                if text:
                    # score_bullets() only returns a bullet that scores > 0 or
                    # is anchored -- a zero-score, non-anchored bullet (a
                    # valid LLM pick, just one with no keyword overlap) comes
                    # back as an empty list, not a 0.
                    _scored = cv_bank.score_bullets(jtext, [b])
                    score = _scored[0]["match_score"] if _scored else 0
                    _add_detail_bullet(detail_texts, detail_texts_raw, detail_ids,
                                        used_phrases, summary_text, text, raw, bid, score)
        else:
            if drop_droppable and target.get("droppable"):
                continue
            budget = max(target["min"], target["max"] - trim_level)
            summary_text = pos["summary_text"]
            ranked_bullets = _rank_bullets_with_fallback(pos["bullets"], jtext)
            detail_texts, detail_texts_raw, detail_ids = [], [], []
            used_phrases = {"_summary_": _notable_phrases(summary_text)}
            for b in ranked_bullets:
                if b["id"] == pos["summary_bullet_id"] or b["id"] in excluded:
                    continue
                if len(detail_texts) >= budget:
                    break
                raw = pick_variant_text(b, jtext)
                text = latex_escape(raw)
                if text:
                    _add_detail_bullet(detail_texts, detail_texts_raw, detail_ids,
                                        used_phrases, summary_text, text, raw,
                                        b["id"], b.get("match_score", 0))

        this_pos_key = position_key(pos["employer"], pos["position_title"])
        jtext_lower = (jtext or "").lower()
        for pin in bullet_pins:
            if pin.get("position_key") != this_pos_key:
                continue
            if not any(cv_bank._kw_in_text(kw, jtext_lower) for kw in pin.get("trigger_keywords", [])):
                continue
            bid = pin.get("bullet_id")
            pinned = bullets_by_id.get(bid)
            if pinned and bid not in excluded:
                raw = pick_variant_text(pinned, jtext)
                text = latex_escape(raw)
                if text and text not in detail_texts:
                    detail_texts.insert(0, text)
                    detail_texts_raw.insert(0, raw)
                    detail_ids.insert(0, (bid, 999))  # never the "weakest" pick

        # Full-entry vs. "Earlier" placement: prefer the LLM's own reasoned
        # call (it weighs relevance/recency/tenure together per job, see
        # generate_cv.txt) when the recommendation gave one; fall
        # back to the older pure keyword-score threshold only when there's
        # no LLM placement to use (stub backend, or a failed call). Looked
        # up from `llm_placement`, NOT `rec`/`llm_recommendation` -- the
        # caller keeps `llm_placement` populated across every fit-retry
        # attempt even after it stops passing `llm_recommendation` for
        # bullet selection, so an overflowing page doesn't also throw
        # away the LLM's placement reasoning (see build_position_groups's
        # docstring and generate_for_job).
        placement_rec = llm_placement.get(pos["period"]) if llm_placement else None
        pos_placement = placement_rec.get("placement") if placement_rec else None
        if pos_placement not in ("full", "earlier"):
            pos_placement = None
        if pos_placement is not None:
            is_earlier = pos_placement == "earlier"
        else:
            is_earlier = pos_score < target.get("earlier_threshold", EARLIER_SCORE_THRESHOLD)

        # Priority-tier safety net: an "anchor"/"core" position is the
        # profile owner's own explicit calibration that it's a reliably
        # strong fit whenever genuinely relevant (domain.json's
        # priority_tiers/priority_tier -- also passed to the LLM as
        # "Priority guidance" text in generate_cv.txt). A single
        # LLM placement call doesn't reliably weigh that subtle a hint
        # against the rest of the prompt -- so when the LLM says "earlier"
        # for one of these positions, trust the human calibration over
        # that one call and keep it full. Deliberately NOT gated on this
        # job's keyword score clearing earlier_threshold: on a job that
        # matches the bullet bank poorly (e.g. a test-automation posting)
        # every core role scores low, and gating on score sent them all to
        # "Earlier", leaving a CV with only the newest roles in full. Off
        # in "llm" generation_mode() -- that band means the profile owner
        # wants the model's own call trusted as-is, guardrail included.
        guardrail_kept = False
        if (is_earlier and pos_placement == "earlier" and mode != "llm"
                and target.get("priority_tier") in ("anchor", "core")
                and pos["period"] not in (unguarded_periods or ())):
            is_earlier = False
            guardrail_kept = True

        # Same safety net, opposite direction: a "situational"/"minor"
        # position is the profile owner's own calibration that it should
        # stay brief by default and only earn a full entry when THIS job
        # actually calls for its specialty (e.g. Abacus/HPC should only
        # go full for an HPC/cluster-heavy posting). The LLM's placement
        # call doesn't reliably hold that line either -- it can place one
        # "full" on a job with no real keyword evidence for the
        # specialty at all. Mirror the anchor/core guard above rather
        # than trusting "full" unconditionally.
        if (not is_earlier and pos_placement == "full" and mode != "llm"
                and target.get("priority_tier") in ("situational", "minor")
                and pos_score < target.get("earlier_threshold", EARLIER_SCORE_THRESHOLD)):
            is_earlier = True

        final_earlier = chron_idx >= EARLIER_PROTECTED_RECENT_COUNT and is_earlier

        # Safety net: the LLM sometimes places a position "full" but still
        # returns zero detail_bullet_ids (e.g. treating the bullet it used
        # as the summary as if that alone satisfied the pick) -- rather
        # than ship a bare, single-bullet "full" entry, fall back to the
        # algorithmic top picks so a compliance slip on the LLM's part
        # doesn't produce a visibly broken CV.
        if rec is not None and not final_earlier and not detail_texts:
            budget = max(1, target.get("max", DEFAULT_BULLET_TARGET["max"]))
            for b in _rank_bullets_with_fallback(pos["bullets"], jtext):
                if b is summary_bullet or b["id"] in excluded:
                    continue
                if len(detail_texts) >= budget:
                    break
                raw = pick_variant_text(b, jtext)
                text = latex_escape(raw)
                if text:
                    _add_detail_bullet(detail_texts, detail_texts_raw, detail_ids,
                                        used_phrases, summary_text, text, raw,
                                        b["id"], b.get("match_score", 0))

        # Hand-written cover-letter voice for this position's selected
        # bullets (cv_bank's "story" field, blank until the profile owner
        # fills it in via the Bullet Editor) -- same selection as the CV
        # itself, just carrying each bullet's narrative sentence alongside
        # its CV text so generate_cover_letter() can stitch from these
        # instead of paraphrasing the bare bullet text. Looked up by ID
        # from detail_ids/pos["summary_bullet_id"] rather than tracked
        # through _add_detail_bullet, since both the LLM-recommendation
        # and algorithmic selection branches already converge on
        # detail_ids by this point.
        summary_bullet_for_story = bullets_by_id.get(pos["summary_bullet_id"])
        summary_story = summary_bullet_for_story.get("story", "") if summary_bullet_for_story else ""
        detail_stories = [bullets_by_id.get(bid, {}).get("story", "") for bid, _score in detail_ids]

        groups.append({
            "employer": latex_escape(pos["employer"]),
            "employer_raw": pos["employer"],
            "position_title": latex_escape(pos["position_title"]),
            "period": latex_escape(pos["period"]),
            "location": latex_escape(pos.get("location", "")),
            "summary": latex_escape(summary_text),
            "summary_raw": summary_text,
            "summary_story": summary_story,
            "bullets": detail_texts,
            "bullets_raw": detail_texts_raw,
            "detail_stories": detail_stories,  # parallel to bullets_raw/detail_bullet_scores, "" where no story's been written yet
            "detail_bullet_scores": detail_ids,  # [(bullet_id, match_score), ...] -- for the fit-retry loop's weakest-bullet drop
            "relevance_rank": rank,
            "placement_source": "llm" if pos_placement is not None else "score_threshold",
            "placement_reasoning": placement_rec.get("reasoning") if placement_rec else None,
            # dynamic per job -- but never the most recent
            # EARLIER_PROTECTED_RECENT_COUNT positions, regardless of
            # placement: a low keyword-overlap score (or a borderline LLM
            # call) on the CURRENT job just means the job posting text
            # didn't happen to repeat much CV jargon, not that the
            # position itself is stale.
            "earlier": final_earlier,
            "guardrail_kept": guardrail_kept and not final_earlier,
            "period_raw": pos["period"],  # unescaped -- matches unguarded_periods
        })
    return groups


def _display_skill_name(kw: str) -> str:
    """Display-only capitalization for cv_bank.keyword_weights() entries
    (all lowercase internally, for matching) -- acronyms and official
    stylizations that plain .title() would get wrong (domain.json's
    "skill_display_overrides", e.g. "hpc" -> "HPC"). Anything not listed
    there just falls back to .title() (e.g. "linux" -> "Linux")."""
    overrides = profile_mod.load_domain_config().get("skill_display_overrides", {})
    return overrides.get(kw, kw.title())


def _skill_redundant_with_label(skill: str, label: str) -> bool:
    """True if the skill name is just the sidebar category heading
    restated, e.g. "linux" under "Linux Administration" -- redundant on
    the printed CV, so it gets dropped from that category's item list."""
    label_words = re.findall(r"[a-z0-9/]+", label.lower())
    return skill.lower() in label_words


def build_skill_categories(bullets: list, jtext: str = "") -> list:
    matched_tags = set()
    for b in bullets:
        matched_tags.update(t.lower() for t in b.get("skill_tags", []))

    jtext_lower = (jtext or "").lower()
    kw_weights = cv_bank.keyword_weights()

    categories = []
    used = set()
    for label, keywords in skill_categories_config():
        matched = [kw for kw in keywords if kw in matched_tags]
        used.update(matched)  # accounted for even if dropped below as redundant -- must not leak into "Other"
        items = [kw for kw in matched if not _skill_redundant_with_label(kw, label)]
        if not items:
            continue
        # a category earns its place either by being genuinely well
        # stocked (3+ real items) or, if thin, by this job actually
        # asking for it -- a thin, job-irrelevant category reads as
        # filler and is dropped rather than shown half-empty. Counts
        # `matched`, not `items`: a skill hidden only because it restates
        # the label (e.g. "linux" under "Linux Administration") is still
        # real evidence for the category -- counting `items` dropped
        # Linux Administration from Linux CVs with just debian+ubuntu left.
        job_relevant = any(cv_bank._kw_in_text(kw, jtext_lower) for kw in keywords)
        if len(matched) < 3 and not job_relevant:
            continue
        # two keyword spellings (e.g. "tcp/ip" and "tcp ip") can share
        # one display name -- show it once, not once per spelling
        seen_display = set()
        display_items = []
        for i in items:
            name = _display_skill_name(i)
            if name.lower() not in seen_display:
                seen_display.add(name.lower())
                display_items.append(name)
        prominence = max((kw_weights.get(i, 0) for i in items), default=0)
        categories.append({
            "label": latex_escape(label),
            "skills": [latex_escape(n) for n in display_items],
            "_job_relevant": job_relevant,
            "_prominence": prominence,
        })

    # order by what this job actually needs first, then by how strong/
    # prominent that skill is for the candidate (domain.json's own
    # keyword_weights calibration) -- not domain.json's fixed declaration
    # order
    categories.sort(key=lambda c: (not c["_job_relevant"], -c["_prominence"]))
    for c in categories:
        del c["_job_relevant"]
        del c["_prominence"]

    # only show leftover tags that are real recognized tech keywords --
    # the CSV's "Core Skill Tags" column also carries internal
    # classification words (e.g. "ownership", "proxies") never meant to
    # be printed as if they were skills -- and only when THIS job's
    # description actually asks for one of them; otherwise "Other" is
    # unrequested filler
    leftover = sorted((matched_tags - used) & set(kw_weights))
    leftover = [kw for kw in leftover if cv_bank._kw_in_text(kw, jtext_lower)]
    if leftover:
        other_label = "Sonstiges" if _active_lang() == "de" else "Other"
        seen_display = set()
        display_items = []
        for i in leftover:
            name = _display_skill_name(i)
            if name.lower() not in seen_display:
                seen_display.add(name.lower())
                display_items.append(name)
        categories.append({"label": other_label, "skills": [latex_escape(n) for n in display_items[:8]]})
    return categories


@observe(as_type="generation", name="_call_llm")
def _call_llm(prompt: str, max_tokens: int = 200, on_progress=None) -> str:
    """Shared backend dispatch for llm_recommend_bullets/generate_intro/
    generate_cover_letter. Returns the raw (un-escaped) model text, or
    raises on failure -- callers fall back to a template on any exception.

    `on_progress`, if given, is called with an incremental token count
    (a delta, not a running total -- callers accumulate) as the response
    arrives. Ollama streams token-by-token so this is a real live signal
    that data is actually moving, not just a stalled connection; the
    anthropic/openai backends aren't streamed here, so they report their
    whole response as one lump delta once it lands."""
    cfg = profile_mod.llm_config()
    backend = cfg["llm_backend"]
    if backend == "anthropic":
        import anthropic
        client = anthropic.Anthropic(api_key=cfg["anthropic_api_key"])
        msg = client.messages.create(
            model=cfg["anthropic_model"],
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
        )
        text = msg.content[0].text.strip()
        get_client().update_current_generation(
            model=cfg["anthropic_model"], input=prompt, output=text,
            usage_details={"input": msg.usage.input_tokens, "output": msg.usage.output_tokens},
        )
        if on_progress:
            on_progress(len(text.split()))
        return text
    if backend == "openai":
        from openai import OpenAI
        client = OpenAI(api_key=cfg["openai_api_key"])
        resp = client.chat.completions.create(
            model=cfg["openai_model"],
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
        )
        text = resp.choices[0].message.content
        if not text:
            raise RuntimeError(f"openai returned no answer text (finish_reason={resp.choices[0].finish_reason!r})")
        text = text.strip()
        get_client().update_current_generation(
            model=cfg["openai_model"], input=prompt, output=text,
            usage_details={"input": resp.usage.prompt_tokens, "output": resp.usage.completion_tokens},
        )
        if on_progress:
            on_progress(len(text.split()))
        return text
    if backend == "custom":
        # Any OpenAI-compatible endpoint -- self-hosted, a proxy, a
        # third-party provider -- base_url/key/model are all freeform,
        # user-supplied settings (settings page), not tied to one provider.
        # Raw HTTP via llm_plugin.custom_chat_completion(), deliberately
        # not the `openai` package -- see that function's docstring: it's
        # just a wrapper around this same JSON-over-HTTP contract, and
        # importing it to reach a non-OpenAI endpoint meant a missing
        # `openai` pip package broke this backend with a confusing,
        # wrong-provider error.
        #
        # A reasoning model spends tokens on an internal chain-of-thought
        # (returned separately as message.reasoning_content, not part of
        # this response's "content" field) before writing the visible
        # answer -- without headroom it can get cut off entirely mid-
        # thought (finish_reason="length", content=None), which is what
        # empirically happened here even at max_tokens+300 on a complex
        # prompt. Tried the usual ways to just turn reasoning off for a
        # request instead (extra_body enable_thinking=False,
        # reasoning_effort="low", a "/no_think" suffix in the prompt) --
        # this particular server/proxy honored none of them, still
        # returning a full reasoning_content every time. So: give it
        # room instead. "Min. tokens per response" (settings page) is a
        # per-call FLOOR, not an addition -- effectively "reasoning
        # budget," since local/self-hosted use has no per-token cost to
        # weigh against reliability. Callers still fall back to their
        # own template/algorithmic path on the RuntimeError below if
        # even that isn't enough for a given call.
        import llm_plugin
        data = llm_plugin.custom_chat_completion(
            [{"role": "user", "content": prompt}],
            max(max_tokens, cfg["custom_min_tokens"]), cfg,
        )
        choice = data["choices"][0]
        text = choice.get("message", {}).get("content")
        if not text:
            raise RuntimeError(f"custom backend returned no answer text (finish_reason={choice.get('finish_reason')!r}) "
                                f"-- if this is a reasoning model, try raising \"Min. tokens per response\" in Settings.")
        text = text.strip()
        usage = data.get("usage", {})
        get_client().update_current_generation(
            model=cfg["custom_model"], input=prompt, output=text,
            usage_details={"input": usage.get("prompt_tokens"), "output": usage.get("completion_tokens")},
        )
        if on_progress:
            on_progress(len(text.split()))
        return text
    if backend == "ollama":
        import requests as req
        host = cfg["ollama_host"]
        model = cfg["ollama_model"]
        timeout = cfg["ollama_timeout"]
        resp = req.post(f"{host}/api/generate",
                         json={"model": model, "prompt": prompt, "stream": True},
                         timeout=timeout, stream=True)
        resp.raise_for_status()
        pieces = []
        final_chunk = {}
        for line in resp.iter_lines():
            if not line:
                continue
            chunk = json.loads(line)
            piece = chunk.get("response", "")
            if piece:
                pieces.append(piece)
                if on_progress:
                    on_progress(1)  # one streamed chunk ~= one token
            if chunk.get("done"):
                final_chunk = chunk
                break
        text = "".join(pieces).strip()
        get_client().update_current_generation(
            model=model, input=prompt, output=text,
            usage_details={"input": final_chunk.get("prompt_eval_count"), "output": final_chunk.get("eval_count")},
        )
        return text
    raise ValueError(f"no real LLM for backend={backend!r}")


LANGUAGE_NAMES = {"en": "English", "de": "Deutsch"}  # native self-name -- the prompt text itself is in that language too

_DEFAULT_OPEN_QUESTION = {
    "en": ("I'd welcome the chance to talk through how that experience applies here -- "
           "what's the biggest priority for whoever takes this on in the first few months?"),
    "de": ("Ich würde mich freuen, in einem Gespräch zu erläutern, wie diese Erfahrung hier "
           "einfließen kann -- was ist die größte Priorität für diese Rolle in den ersten Monaten?"),
}

_DEFAULT_THANKS = {
    "en": "Thank you for your time and consideration.",
    "de": "Vielen Dank für Ihre Zeit und Ihre Aufmerksamkeit.",
}

# Opening sentence of the factual fallback letter. The greeting and sign-off
# belong to each profile's cover_letter.tex.jinja (so they're in that
# profile's own language and the user can edit them).
_COVER_LETTER_OPENING = {
    "en": "I'm writing about the {title} opening.",
    "de": "ich schreibe Ihnen bezüglich der Position als {title}.",
}

# Swapped in for the prompt's $achievement_mode_note placeholder only when
# at least one selected bullet has a hand-written "Cover Letter Story" (see
# cv_bank.load_csv_bullets) -- tells the model these lines are not bare CV
# bullets to paraphrase but already-written first-person sentences, so the
# normal "don't copy word-for-word" instruction doesn't apply to them.
# Empty string (no note at all) when no story text was found, which keeps
# today's paraphrase-from-bullets behavior unchanged.
_STORY_MODE_NOTE = {
    "en": ("The lines below are not bare CV bullets -- they're short, first-person sentences "
           "I already wrote myself. Stitch the strongest 3-5 of them into the letter with "
           "natural transitions, but keep each one's own wording and claims close to as-written "
           "rather than paraphrasing them into generic cover-letter language. This overrides any "
           "later instruction to not copy CV wording or to paraphrase accomplishments -- that "
           "instruction is about bare bullets, not about these already-written sentences."),
    "de": ("Die folgenden Zeilen sind keine bloßen CV-Stichpunkte, sondern kurze, bereits von mir "
           "selbst geschriebene Sätze in der Ich-Perspektive. Füge die 3-5 stärksten davon mit "
           "natürlichen Übergängen in den Brief ein, aber halte dich bei Formulierung und Aussage "
           "nah am Original, statt sie in generische Bewerbungssprache umzuformulieren. Das "
           "überschreibt jede spätere Anweisung, CV-Formulierungen zu vermeiden oder Erfolge "
           "umzuformulieren -- jene Anweisung betrifft bloße Stichpunkte, nicht diese bereits "
           "ausformulierten Sätze."),
}

# A model asked for "the letter body only" still sometimes adds a subject
# line, a greeting, a sign-off or an OPENING:/BODY: style label -- all of
# which the template already supplies -- so clean_generated_letter strips
# them from the MODEL'S output. Only that: text a person typed or edited is
# rendered exactly as written (letter_paragraphs never strips anything).
# The patterns are deliberately strict -- a greeting is a short line that
# ends the way a greeting does (comma/colon/!) and contains no sentence
# punctuation (titles like "Dr." aside), a sign-off is a short line that
# doesn't end like a sentence -- so a real sentence that merely begins with
# "Hi-performance", "Dear colleagues are ..." or "Sincerely interested ..."
# is kept.
_LETTER_LABEL_RE = re.compile(r"^\s*(?:OPENING|INTRO|BODY|CLOSING|CONCLUSION)\s*:\s*", re.IGNORECASE)
_LETTER_HEAD_RE = re.compile(r"^\s*(?:subject|betreff|re)\s*:|^\s*#+\s", re.IGNORECASE)
_LETTER_GREETING_RE = re.compile(
    r"^\s*(?:dear|hello|hi|hallo|sehr geehrte[rsnm]?|liebe[rsnm]?|guten tag|to whom it may concern)\b"
    r"(?:[^.!?\n]|\b(?:Mr|Mrs|Ms|Dr|Prof|Hr|Fr)\.)*[,:!]\s*$", re.IGNORECASE)
_LETTER_SIGNOFF_RE = re.compile(
    r"^\s*(?:best regards|kind regards|warm regards|best wishes|with (?:kind|best|warm|many) regards|"
    r"regards|sincerely|yours (?:sincerely|faithfully|truly)|respectfully|cheers|best|"
    r"mit (?:freundlichen|besten|herzlichen) grüßen|mit freundlichem gruß|freundliche grüße|"
    r"viele grüße|beste grüße|herzliche grüße|hochachtungsvoll|mfg)\b", re.IGNORECASE)


def _is_greeting_line(line: str, next_line: str) -> bool:
    if not _LETTER_GREETING_RE.match(line) or len(line.split()) > 9:
        return False
    nxt = next_line.strip()
    # a greeting is followed by a new sentence (or nothing); a line that merely
    # ends in a comma because the text wrapped there continues in lowercase
    return not nxt or nxt[0].isupper() or nxt[0].isdigit()


def _is_signoff_line(line: str) -> bool:
    s = line.strip()
    words = s.split()
    if not _LETTER_SIGNOFF_RE.match(s) or len(words) > 8:
        return False
    if re.search(r"[.?]\s*$", s) and len(words) > 3:   # "Best regards." -- but not a sentence
        return False
    return not re.search(r"[.?!]\s+\S", s)             # no sentence break mid-line


def _split_paragraphs(text: str) -> list:
    """Blank-line separated paragraphs; single newlines inside one are just
    wrapping. No content is removed."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    paras = [re.sub(r"\s*\n\s*", " ", p).strip() for p in re.split(r"\n\s*\n", text)]
    return [p for p in paras if p]


def letter_paragraphs(text: str) -> list:
    """A cover letter (generated or hand-edited) as its list of paragraphs,
    exactly as written -- nothing is stripped (see clean_generated_letter
    for the model-output clean-up that runs once, at generation time)."""
    return _split_paragraphs(text)


def clean_generated_letter(raw: str) -> str:
    """The model's output as the plain letter text that gets saved: strips a
    subject/heading line and a greeting from the top, a sign-off (and the
    name lines under it) from the bottom, and any OPENING:/BODY: style
    labels; paragraphs come back separated by one blank line. If the model
    used single newlines between paragraphs, each line becomes one."""
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n")
    # a label (old three-block style output) always starts a new paragraph,
    # even when the model didn't leave a blank line before it
    text = re.sub(r"\n(?=[ \t]*(?:OPENING|INTRO|BODY|CLOSING|CONCLUSION)[ \t]*:)", "\n\n", text, flags=re.IGNORECASE)
    lines = [ln.rstrip() for ln in text.split("\n")]

    i = 0
    while True:                                   # head: subject / heading / greeting lines
        while i < len(lines) and not lines[i].strip():
            i += 1
        if i >= len(lines):
            break
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if _LETTER_HEAD_RE.match(lines[i]) or _is_greeting_line(lines[i], nxt):
            i += 1
            continue
        break
    lines = lines[i:]

    nonempty = [k for k, ln in enumerate(lines) if ln.strip()]
    for k in reversed(nonempty[-6:]):             # tail: a sign-off line, then only name-like lines
        if _is_signoff_line(lines[k]):
            after = [lines[j].strip() for j in range(k + 1, len(lines)) if lines[j].strip()]
            if all(len(a.split()) <= 6 and not re.search(r"[.?!]\s*$", a) for a in after):
                lines = lines[:k]
            break

    paras = [_LETTER_LABEL_RE.sub("", p).strip() for p in _split_paragraphs("\n".join(lines))]
    paras = [p for p in paras if p]
    if len(paras) <= 1:
        single = [ln.strip() for ln in "\n".join(lines).split("\n") if ln.strip()]
        if len(single) >= 3:
            paras = [_LETTER_LABEL_RE.sub("", ln).strip() for ln in single]
    return "\n\n".join(paras)


def letter_blocks(text: str) -> dict:
    """Split a generated letter into the template's three slots: the first
    paragraph is the intro, the last is the conclusion, everything between
    is the body (blank-line separated). Two paragraphs -> no body; one ->
    just an intro."""
    paras = letter_paragraphs(text)
    if not paras:
        return {"intro": "", "body": "", "conclusion": ""}
    if len(paras) == 1:
        return {"intro": paras[0], "body": "", "conclusion": ""}
    return {"intro": paras[0], "body": "\n\n".join(paras[1:-1]), "conclusion": paras[-1]}


def generate_cover_letter(job: dict, groups: list, profile: dict, on_progress=None) -> str:
    """The letter body as plain text -- paragraphs separated by blank lines,
    no greeting and no sign-off (the profile's cover_letter.tex.jinja
    supplies both, in that profile's language). The model writes a normal
    letter; render_cover_letter_tex then splits it by paragraph into the
    template's intro (first paragraph), body (the middle ones) and
    conclusion (last). If the LLM is unavailable, or returns fewer than
    two usable paragraphs, a short factual three-paragraph fallback is
    used instead. Language is a property of the active profile (see
    _active_lang), not a per-call choice -- the achievement bullets it
    draws from already come from that profile's own bullet bank (see
    generate_for_job), so the whole letter stays one language."""
    lang = _active_lang()
    by_relevance = sorted(groups, key=lambda g: g["relevance_rank"])
    top = by_relevance[:2]
    company = job.get("company") or "your team"
    title = strip_gender_marker(job.get("title") or "") or "this role"

    fallback_opening = _COVER_LETTER_OPENING.get(lang, _COVER_LETTER_OPENING["en"]).format(title=title).strip()
    fallback_body = top[0]["summary_raw"] if top else ""
    fallback_closing = (_DEFAULT_OPEN_QUESTION.get(lang, _DEFAULT_OPEN_QUESTION["en"]) + " "
                        + _DEFAULT_THANKS.get(lang, _DEFAULT_THANKS["en"]))
    fallback = "\n\n".join(p for p in (fallback_opening, fallback_body, fallback_closing) if p)

    if profile_mod.llm_config()["llm_backend"] != "stub":
        # Prefer hand-written stories over raw bullet text when they exist --
        # pooled from a wider slice (top 4, not just top 2) since these are
        # short sentences meant to be picked from, not paraphrased. Falls
        # straight back to the original bullet-paraphrasing behavior once
        # no selected bullet in this job's groups has a story yet.
        story_pool = []
        for g in by_relevance[:4]:
            if g.get("summary_story"):
                story_pool.append(g["summary_story"])
            story_pool.extend(s for s in g.get("detail_stories", []) if s)

        if story_pool:
            achievements = "\n".join("- " + s for s in story_pool)
            achievement_mode_note = _STORY_MODE_NOTE.get(lang, _STORY_MODE_NOTE["en"])
        else:
            achievements = "\n".join(
                ["- " + g["summary_raw"] for g in top] +
                ["- " + b for g in top for b in g["bullets_raw"][:2]]
            )
            achievement_mode_note = ""

        prompt = _load_prompt("cover_letter").safe_substitute(
            achievements=achievements, title=title, company=company,
            description=(job.get("description") or "")[:800],
            language=LANGUAGE_NAMES.get(lang, "English"),
            examples=_load_cover_letter_examples(),
            achievement_mode_note=achievement_mode_note,
            identity_theme=_load_identity_theme(),
        )

        try:
            raw = _call_llm(prompt, max_tokens=800, on_progress=on_progress)
            cleaned = clean_generated_letter(raw)
            if len(letter_paragraphs(cleaned)) >= 2:
                return cleaned
        except Exception:
            pass  # fall through to the factual fallback below

    return fallback


def _intro_fallback_text(lang: str, base: str, top_employers_raw: list) -> str:
    """The template intro sentence used both on the stub backend and when
    a real backend's LLM call raises -- kept in one place so the two
    call sites can't drift apart on language (see generate_intro)."""
    if lang == "de":
        employers_txt = ", ".join(top_employers_raw) if top_employers_raw else "produktiven Linux-Umgebungen"
        return (f"{base} mit praktischer Erfahrung bei {employers_txt}, mit Fokus auf zuverlässige, "
                f"automatisierte Infrastruktur, relevant für diese Rolle.")
    employers_txt = ", ".join(top_employers_raw) if top_employers_raw else "production Linux environments"
    return (f"{base} with hands-on experience across {employers_txt}, focused on reliable, "
            f"automated infrastructure relevant to this role.")


def generate_intro(job: dict, groups: list, profile: dict, on_progress=None) -> str:
    """One small LLM call for a factual intro paragraph, prompted to use
    only the selected bullets/skills (which already come from the active
    profile's bullet bank, see generate_for_job) -- falls back to a
    template sentence (in the active profile's own language, see
    _intro_fallback_text) on the stub backend or if a real backend's LLM
    call raises."""
    backend = profile_mod.llm_config()["llm_backend"]
    lang = _active_lang()
    # Only ever draw from positions actually shown as full entries in the
    # body -- groups sorted by pure keyword relevance_rank could otherwise
    # surface a position's bullet here while build_position_groups placed
    # that same position "earlier" (a separate, LLM-reasoned call weighing
    # recency/tenure too, not just keyword overlap), producing an intro
    # that name-drops or paraphrases a role the CV then buries as a
    # one-line mention right below it.
    full_by_relevance = sorted((g for g in groups if not g.get("earlier")), key=lambda g: g["relevance_rank"])
    by_relevance = full_by_relevance or sorted(groups, key=lambda g: g["relevance_rank"])
    top_employers_raw = [g["employer_raw"] for g in by_relevance[:3]]

    if backend == "stub":
        base = profile.get("default_title", "Senior Linux Administrator")
        return latex_escape(_intro_fallback_text(lang, base, top_employers_raw))

    highlights = "\n".join(
        ["- " + g["summary_raw"] for g in by_relevance[:3]] +
        ["- " + b for g in by_relevance[:3] for b in g["bullets_raw"][:2]]
    )
    prompt = _load_prompt("intro").safe_substitute(
        title=job.get("title"), company=job.get("company"), highlights=highlights,
        language=LANGUAGE_NAMES.get(lang, "English"),
    )

    try:
        return latex_escape(_call_llm(prompt, max_tokens=200, on_progress=on_progress))
    except Exception:
        pass

    base = profile.get("default_title", "Senior Linux Administrator")
    return latex_escape(_intro_fallback_text(lang, base, top_employers_raw))


def _tex_env(template_dir: Path, variable_delims=(r"\VAR{", "}")) -> jinja2.Environment:
    """The LaTeX-safe Jinja environment every template here uses: plain
    { } is LaTeX syntax, so logic is \\BLOCK{...} and comments are \\#{...}.
    Values default to \\VAR{...} (the CV template); the cover letter
    template passes ("<<", ">>") so its placeholders read <<intro>>."""
    return jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(template_dir)),
        block_start_string=r"\BLOCK{", block_end_string="}",
        variable_start_string=variable_delims[0], variable_end_string=variable_delims[1],
        comment_start_string=r"\#{", comment_end_string="}",
        trim_blocks=True, lstrip_blocks=True,
        autoescape=False,
    )


def _header_context(job: dict, profile: dict) -> dict:
    """The header values shared by the CV and the cover letter (name, the
    job's title, contact line, nationality/visa, languages, links, photo),
    already LaTeX-escaped -- one definition so both documents' headers
    always say the same thing."""
    languages = [{"name": latex_escape(l["name"]), "level": latex_escape(l["level"])}
                 for l in profile.get("languages", [])]
    languages_line = " / ".join(f"{l['name']} {l['level']}" for l in languages)

    nationality = latex_escape(profile.get("nationality", ""))
    visa = latex_escape(profile.get("visa", ""))
    nationality_line = f"{nationality}, {visa}" if visa else nationality

    # Optional -- omitted entirely (no error) if unset or the file doesn't
    # exist. A relative path resolves against the profile's own directory
    # (not the repo root), so a photo travels with the profile like
    # everything else it owns.
    photo_path = ""
    raw_photo = profile.get("photo_path", "")
    if raw_photo:
        p = Path(raw_photo)
        if not p.is_absolute():
            profile_dir = profile_mod.active_profile_dir()
            p = (profile_dir / p) if profile_dir else (BASE / p)
        if p.exists():
            photo_path = str(p)

    return dict(
        photo_path=photo_path,
        name=latex_escape(profile.get("name", "")),
        title=latex_escape(strip_gender_marker(job.get("title")) or profile.get("default_title", "")),
        location=latex_escape(profile.get("location", "")),
        phone=latex_escape(profile.get("phone", "")),
        email=latex_escape(profile.get("email", "")),
        nationality_line=nationality_line,
        languages_line=languages_line,
        links=[{"label": latex_escape(l["label"]), "url": latex_escape_url(l["url"])} for l in profile.get("links", [])],
    )


def render_tex_single(job: dict, profile: dict, groups: list,
                       skill_categories: list, intro: str) -> str:
    """Single-column style: skills near the top, education/certificates at
    the bottom. Each position's "earlier" flag (build_position_groups,
    driven by its own keyword relevance to THIS job vs
    EARLIER_SCORE_THRESHOLD -- not a fixed property of the position) sends
    it to a compact one-line list at the end of the experience section
    instead of a full jobheader+bullets entry -- everything else stays
    chronological within its own group."""
    labels = SECTION_LABELS.get(_active_lang(), SECTION_LABELS["en"])
    full_groups = [g for g in groups if not g.get("earlier")]
    earlier_groups = [g for g in groups if g.get("earlier")]

    template_path = profile_mod.template_path()
    template = _tex_env(template_path.parent).get_template(template_path.name)

    return template.render(
        **_header_context(job, profile),
        # no _colon_break here (unlike the sidebar style) -- this layout has
        # a full-width column, no need to force "Degree: Major" onto two lines
        education=[{"school": latex_escape(e["school"]),
                    "degree": latex_escape(e["degree"]), "year": latex_escape(e["year"])}
                   for e in profile.get("education", [])],
        certificates=[{"name": latex_escape(c["name"]), "id": latex_escape(c["id"]), "date": latex_escape(c["date"])}
                      for c in profile.get("certificates", [])],
        projects=[{"title": latex_escape(p["title"]), "period": latex_escape(p["period"]),
                   "location": latex_escape(p["location"]), "summary": latex_escape(p["summary"]),
                   "url": p.get("url", ""), "link_label": latex_escape(p.get("link_label", ""))}
                  for p in profile.get("projects", [])],
        skill_categories=skill_categories,
        full_groups=full_groups,
        earlier_groups=earlier_groups,
        intro=intro,
        labels=labels,
    )


def _paragraphs_tex(text: str) -> str:
    """Blank-line separated paragraphs -> LaTeX-escaped, same separation."""
    return "\n\n".join(latex_escape(p) for p in text.split("\n\n") if p.strip())


def render_cover_letter_tex(job: dict, profile: dict, letter_text: str) -> str:
    """The profile's cover_letter.tex.jinja filled in with the generated
    letter: its first paragraph is <<intro>>, the last <<conclusion>>,
    everything between <<body>> (see letter_blocks). The header comes from
    the same _header_context as the CV, so the two documents match."""
    template_path = profile_mod.cover_letter_template_path()
    template = _tex_env(template_path.parent, variable_delims=("<<", ">>")).get_template(template_path.name)
    blocks = letter_blocks(letter_text)
    return template.render(
        **_header_context(job, profile),
        company=latex_escape(job.get("company") or ""),
        intro=_paragraphs_tex(blocks["intro"]),
        body=_paragraphs_tex(blocks["body"]),
        conclusion=_paragraphs_tex(blocks["conclusion"]),
    )


def build_cover_letter_pdf(job: dict, letter_path: Path) -> dict:
    """Render the cover letter from its plain-text source (cover_letter.txt
    -> cover_letter.tex) and compile it to a PDF. This overwrites any
    hand-edited .tex (the review page's "Save text & rebuild" does exactly
    that on purpose); a stale PDF from an earlier build is removed first so
    a failed build can never leave an old letter looking current."""
    tex_path = letter_path.with_suffix(".tex")
    tex_path.with_suffix(".pdf").unlink(missing_ok=True)
    tex_path.write_text(
        render_cover_letter_tex(job, profile_mod.load_profile(), letter_path.read_text(encoding="utf-8")),
        encoding="utf-8")
    result = compile_pdf(tex_path)
    return {
        "ok": result["ok"],
        "page_count": result["page_count"],
        "tex_path": str(tex_path),
        "pdf_path": str(tex_path.with_suffix(".pdf")) if result["ok"] else None,
        "log_tail": result["log_tail"],
    }


def _pdf_page_count(pdf_path: Path) -> int:
    try:
        proc = subprocess.run(["pdfinfo", str(pdf_path)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
        m = re.search(r"^Pages:\s+(\d+)", proc.stdout, re.MULTILINE)
        return int(m.group(1)) if m else -1
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return -1


def compile_pdf(tex_path: Path) -> dict:
    outdir = tex_path.parent
    try:
        proc = subprocess.run(
            ["latexmk", "-pdf", "-interaction=nonstopmode", "-halt-on-error",
             f"-output-directory={outdir}", str(tex_path)],
            cwd=str(outdir), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        )
    except FileNotFoundError:
        proc = subprocess.run(
            ["pdflatex", "-interaction=nonstopmode", "-halt-on-error",
             f"-output-directory={outdir}", str(tex_path)],
            cwd=str(outdir), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        )
        subprocess.run(
            ["pdflatex", "-interaction=nonstopmode", "-halt-on-error",
             f"-output-directory={outdir}", str(tex_path)],
            cwd=str(outdir), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        )
    pdf_path = tex_path.with_suffix(".pdf")
    ok = pdf_path.exists() and proc.returncode == 0
    log_path = tex_path.with_suffix(".log")
    log_text = log_path.read_text(encoding="utf-8", errors="ignore") if log_path.exists() else ""
    overfull_vbox = len(re.findall(r"Overfull \\vbox", log_text))
    return {
        "ok": ok,
        "page_count": _pdf_page_count(pdf_path) if ok else -1,
        "overfull_vbox": overfull_vbox,
        "log_tail": (proc.stdout + proc.stderr)[-4000:],
    }


def slugify(text: str) -> str:
    text = re.sub(r"[^a-zA-Z0-9]+", "_", text or "").strip("_")
    return text or "job"


def generate_for_job(job_id: int, on_progress=None) -> dict:
    """Generates a CV entirely in the active profile's language: bullets
    come from that profile's own bullet_bank.csv (cv_bank.build_bullet_store,
    never mixed with another language), the LLM is instructed to write the
    intro/cover-letter text in that language, and the section headers
    switch too (SECTION_LABELS, via _active_lang) -- no English/German
    mixing within one generated CV. Layout is always the single-column
    template (render_tex_single) -- each profile owns its own
    template.tex.jinja (profile.template_path()).

    `on_progress`, if given, is called with a running total token count
    across every LLM call this generation makes (bullet recommendation,
    intro, cover letter) -- a live signal that the model is actually
    streaming data back, not just hung (see _call_llm)."""
    token_total = 0

    def _bump(delta):
        nonlocal token_total
        token_total += delta
        if on_progress:
            on_progress(token_total)

    profile_data = profile_mod.load_profile()
    job = get_job(job_id)
    jtext = job_text(job)
    bullets = cv_bank.build_bullet_store()

    # Unlike the Experience section's top-24 detail bullets, the Skills
    # line uses the full positively-scoring pool -- it's cheaper to trim
    # an over-full skills line by hand than to notice a skill silently
    # missing, and capping to 24 here let near-duplicate bullets crowd
    # out tags that only appeared on one or two lower-ranked bullets.
    all_bullets_for_skills = cv_bank.dedupe_by_similarity_group(cv_bank.score_bullets(jtext, bullets))
    skill_categories = build_skill_categories(all_bullets_for_skills, jtext)

    dir_name = f"{slugify(job.get('company'))}_{slugify(job.get('title'))}_{job_id}"
    cv_outdir = profile_mod.generated_cv_dir() / dir_name
    cv_outdir.mkdir(parents=True, exist_ok=True)
    tex_path = cv_outdir / "cv.tex"

    timeline = cv_bank.build_position_timeline(bullets)
    llm_recommendation = llm_recommend_bullets(job, timeline, on_progress=_bump)  # None on stub backend / failure
    if llm_recommendation:
        print(f"[generate_cv] LLM placement reasoning for job {job_id} ({job.get('company')} -- {job.get('title')}):")
        for period, rec in llm_recommendation.items():
            print(f"  {period}: {rec.get('placement', '?')} -- {rec.get('reasoning', '(no reasoning given)')}")

    trim_level = 0
    drop_droppable = False
    excluded_ids = set()
    weak_drop_count = 0
    unguarded_periods = set()
    attempts = []
    intro = None

    # Each guardrail demotion (see the end of the loop) resets the other
    # levers and earns a fresh MAX_FIT_ITERATIONS budget, so the
    # remaining full entries get their bullets back before trimming
    # starts over.
    max_attempts = MAX_FIT_ITERATIONS
    attempt = 0
    while attempt < max_attempts:
        attempt += 1
        # the LLM's bullet picks get exactly one shot (attempt 1); if it
        # doesn't fit, retries degrade to the algorithmic fixed-target
        # system for WHICH bullets to show rather than trying to
        # renegotiate the LLM's selection. Its full/earlier PLACEMENT
        # call is a separate, stickier decision -- stays in effect on
        # every attempt (see build_position_groups's docstring) so a
        # page-overflow retry doesn't quietly undo carefully-reasoned
        # placement just because the bullet budget needed to shrink.
        use_llm = llm_recommendation if attempt == 1 else None
        groups = build_position_groups(job, jtext, trim_level=trim_level, drop_droppable=drop_droppable,
                                        llm_recommendation=use_llm, llm_placement=llm_recommendation,
                                        excluded_ids=excluded_ids, bullets=bullets,
                                        unguarded_periods=unguarded_periods)
        if intro is None:  # only generate once (short summary text, unaffected by bullet trimming) -- avoids repeat LLM calls across retries
            intro = generate_intro(job, groups, profile_data, on_progress=_bump)
        tex_content = render_tex_single(job, profile_data, groups, skill_categories, intro)
        tex_path.write_text(tex_content, encoding="utf-8")

        result = compile_pdf(tex_path)
        attempts.append({"attempt": attempt, "used_llm_recommendation": use_llm is not None,
                          "trim_level": trim_level, "drop_droppable": drop_droppable,
                          "excluded_count": len(excluded_ids),
                          "unguarded_count": len(unguarded_periods),
                          "page_count": result["page_count"], "overfull_vbox": result["overfull_vbox"]})

        if not result["ok"]:
            break  # a hard LaTeX error isn't something shrinking content fixes
        if result["page_count"] == 2 and result["overfull_vbox"] == 0:
            break

        # On overflow, first drop the single weakest currently-included
        # bullet CV-wide (cheapest, most surgical cut -- one bullet, not a
        # whole position's budget), up to WEAK_DROP_CAP times. Once that's
        # exhausted (or nothing left to rank), fall back to shrinking every
        # position's budget toward its own floor, then dropping the sole
        # "droppable" position entirely. Once every lever is exhausted,
        # further iterations would just re-render the same content.
        weakest = None
        if weak_drop_count < WEAK_DROP_CAP:
            weakest = min(
                ((bid, score) for g in groups for bid, score in g.get("detail_bullet_scores", [])),
                key=lambda t: t[1], default=None,
            )
        if weakest is not None:
            excluded_ids.add(weakest[0])
            weak_drop_count += 1
        elif trim_level < 5:
            trim_level += 1
        elif not drop_droppable:
            drop_droppable = True
        else:
            # Last lever: hand the oldest position the anchor/core
            # guardrail kept full back to the LLM's "earlier" call, then
            # start the cheaper levers over with that space freed up.
            kept = [g for g in groups if g.get("guardrail_kept")]
            if not kept:
                break
            unguarded_periods.add(kept[-1]["period_raw"])  # groups are newest-first
            trim_level = 0
            drop_droppable = False
            excluded_ids = set()
            weak_drop_count = 0
            max_attempts = attempt + MAX_FIT_ITERATIONS

    cover_letter_dir = profile_mod.generated_cover_letter_dir() / dir_name
    cover_letter_dir.mkdir(parents=True, exist_ok=True)
    cover_letter_path = cover_letter_dir / "cover_letter.txt"
    try:
        cover_letter_path.write_text(generate_cover_letter(job, groups, profile_data, on_progress=_bump), encoding="utf-8")
        cover = build_cover_letter_pdf(job, cover_letter_path)
    except Exception as e:  # a letter problem must never cost the CV itself
        cover = {"ok": False, "page_count": -1, "tex_path": None, "pdf_path": None,
                 "log_tail": f"{type(e).__name__}: {e}"}

    return {
        "cover_letter_ok": cover["ok"],
        "cover_letter_page_count": cover["page_count"],
        "cover_letter_pdf_path": cover["pdf_path"],
        "cover_letter_log_tail": cover["log_tail"],
        "ok": result["ok"],
        "fit_ok": result["ok"] and result["page_count"] == 2 and result["overfull_vbox"] == 0,
        "page_count": result["page_count"],
        "overfull_vbox": result["overfull_vbox"],
        "attempts": attempts,
        "tex_path": str(tex_path),
        "pdf_path": str(tex_path.with_suffix(".pdf")) if result["ok"] else None,
        "cover_letter_path": str(cover_letter_path) if cover_letter_path.exists() else None,
        "log_tail": result["log_tail"],
    }


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python3 generate_cv.py <job_id>")
        sys.exit(1)
    result = generate_for_job(int(sys.argv[1]))
    if not result["ok"]:
        print(f"FAILED to compile. Log tail:\n{result['log_tail']}")
        sys.exit(1)
    status = "fits cleanly" if result["fit_ok"] else \
        f"page_count={result['page_count']} overfull_vbox={result['overfull_vbox']} (best effort after {len(result['attempts'])} attempts)"
    print(f"OK ({status}): {result['pdf_path']}")
