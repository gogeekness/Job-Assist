#!/usr/bin/env python3
"""
Eval harness: how often does llm_recommend_bullets() agree with what
Richard actually kept in his real, sent CVs?

Important caveat (read before trusting the numbers): the LLM's
in-the-moment suggestion at generation time is never persisted anywhere
(see generate_cv.generate_for_job) -- only the final .tex survives, which
may carry hand edits made in CV Review. So there is no stored "original
suggestion" to diff against for past CVs. What this script actually does
instead is re-run TODAY's recommender (current bullet bank, current
backend/model) against each past job's real posting, and diff that fresh
pick against the bullet IDs recovered from the saved cv.tex. That measures
today's rater against real past decisions, not the rater as it behaved on
the day each CV was made -- the bullet bank and prompt may well have
changed since. Good enough to answer "does the current recommender agree
with Richard's actual judgment," not "how did it drift over time."

Matching final .tex text back to bullet IDs: the LLM only ever selects
bullet IDs (see profiles/*/prompts/generate_cv.txt) -- the rendered prose
comes from generate_cv.pick_variant_text(), a deterministic keyword-based
pick among a bullet's pre-written variants. So a final bullet's text
should equal one of its bullet's variant texts exactly, UNLESS Richard
hand-edited the wording in CV Review, in which case only a fuzzy match
will find it (and that's flagged as "edited", not treated as a clean
match).

Usage:
    python3 eval_bullet_agreement.py [--profile RICHARD-EN-01 RICHARD-DE-01] [--json report.json]

Run from anywhere; it switches the active profile itself for each profile
it evaluates and restores whatever was active before it ran.
"""
import argparse
import difflib
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

import cv_bank
import generate_cv
import profile as profile_mod

REPO = Path(__file__).resolve().parent
MATCH_THRESHOLD = 0.72  # below this, a recovered bullet counts as "unmatched" rather than "edited"

_ESCAPE_UNDO = {
    r"\%": "%", r"\&": "&", r"\_": "_", r"\$": "$", r"\#": "#",
    r"\textasciitilde{}": "~", r"\textbackslash{}": "\\",
}


def normalize(text: str) -> str:
    """Same cleanup cv_bank uses for .tex-sourced bullets, plus undoing
    generate_cv.latex_escape()'s backslash escapes -- the two were written
    for opposite directions (parsing an archived .tex vs. escaping fresh
    text for one), so neither alone round-trips a generated CV's bullets."""
    text = cv_bank._strip_tex_markup(text or "")
    for esc, plain in _ESCAPE_UNDO.items():
        text = text.replace(esc, plain)
    text = text.replace("---", "\u2014").replace("--", "\u2013")
    return re.sub(r"\s+", " ", text).strip().lower()


def resolve_tex_path(raw_path: str) -> "Path | None":
    """job_state.db rows written before the repo's move from
    ~/Documents/Git/Job-Assist to ~/Git/Job-Assist still carry the old
    absolute prefix; the files themselves live under this repo now."""
    if not raw_path:
        return None
    p = Path(raw_path)
    if p.exists():
        return p
    if not p.is_absolute():
        p2 = REPO / raw_path
        if p2.exists():
            return p2
    for marker in ("/generated/", "/profiles/"):
        if marker in raw_path:
            candidate = REPO / (marker.lstrip("/") + raw_path.split(marker, 1)[1])
            if candidate.exists():
                return candidate
    return None


def extract_final_bullets(tex_path: Path):
    """-> (full: {normalized_period: [normalized_item_text, ...]},
            earlier: {normalized_period})
    Parses one generated cv.tex using the shared template's own structure:
    \\jobentry{title}{period}{employer}{location} followed by an itemize
    block for a "full" position, and a trailing Earlier/Frühere Positionen
    itemize list (one line per position, period inside the label) for the
    rest."""
    text = tex_path.read_text(encoding="utf-8")
    chunks = re.split(r"(?=\\jobentry\{)", text)

    full = {}
    for chunk in chunks:
        m = re.match(r"\\jobentry\{[^}]*\}\{([^}]*)\}\{[^}]*\}\{[^}]*\}", chunk)
        if not m:
            continue
        period = normalize(m.group(1))
        body = chunk[m.end():]
        body = re.split(r"\\section\*\{(?:Earlier|Fr\u00fchere Positionen)\}", body)[0]
        raw_items = re.split(r"\\item(?:\[[^\]]*\])?", body)[1:]
        items = []
        for raw in raw_items:
            raw = raw.split(r"\end{itemize}")[0]
            norm = normalize(raw)
            if norm:
                items.append(norm)
        full[period] = items

    earlier = set()
    m = re.search(r"\\section\*\{(?:Earlier|Fr\u00fchere Positionen)\}(.*?)(?:\\section\*\{|\\end\{document\})", text, re.S)
    if m:
        for label_line in re.findall(r"\\textbf\{([^}]*)\}", m.group(1)):
            pm = re.search(r"\(([^()]*\d{4}[^()]*)\)", label_line)
            if pm:
                earlier.add(normalize(pm.group(1)))
    return full, earlier


def match_bullet(item_text: str, candidates: list):
    """Best (bullet, variant_label, ratio) for one recovered item of text
    against one position's real bullets. Exact match against any variant
    wins outright; otherwise the closest fuzzy match, so a hand-edited
    bullet is still recognized as "that bullet, edited" rather than lost."""
    best = (None, None, 0.0)
    for b in candidates:
        for v in b["variants"]:
            vt = normalize(v["text"])
            if vt == item_text:
                return (b, v["label"], 1.0)
            ratio = difflib.SequenceMatcher(None, vt, item_text).ratio()
            if ratio > best[2]:
                best = (b, v["label"], ratio)
    return best


def eval_job(job_id: int, timeline: list, bullets_by_period: dict):
    job = generate_cv.get_job(job_id)
    tex_path = resolve_tex_path(job.get("cv_tex_path"))
    if tex_path is None:
        return {"job_id": job_id, "title": job.get("title"), "company": job.get("company"),
                "error": f"cv.tex not found (recorded path: {job.get('cv_tex_path')!r})"}

    try:
        llm_rec = generate_cv.llm_recommend_bullets(job, timeline)
    except Exception as exc:  # local model hiccup, bad JSON, etc. -- still want the rest of the sweep to run
        llm_rec = None
        llm_error = str(exc)
    else:
        llm_error = None if llm_rec is not None else "returned None (stub backend, rule mode, or a bad response)"

    full_items, earlier_periods = extract_final_bullets(tex_path)

    positions_report = []
    for pos in timeline:
        period_norm = normalize(pos["period"])
        if period_norm in full_items:
            final_placement = "full"
        elif period_norm in earlier_periods:
            final_placement = "earlier"
        else:
            final_placement = "not_found"  # period string drifted between bank and this old CV

        rec = (llm_rec or {}).get(pos["period"])
        llm_placement = rec.get("placement") if rec else None

        entry = {
            "employer": pos["employer"], "period": pos["period"],
            "final_placement": final_placement, "llm_placement": llm_placement,
        }

        if final_placement == "full" and rec and rec.get("placement") == "full":
            llm_ids = {rec.get("summary_bullet_id")} | set(rec.get("detail_bullet_ids") or [])
            llm_ids.discard(None)

            recovered_ids, edited, unmatched = set(), [], []
            for item_text in full_items[period_norm]:
                b, label, ratio = match_bullet(item_text, pos["bullets"])
                if b is None or ratio < MATCH_THRESHOLD:
                    unmatched.append(item_text)
                    continue
                recovered_ids.add(b["id"])
                if ratio < 0.999:
                    edited.append({"bullet_id": b["id"], "variant": label, "similarity": round(ratio, 3)})

            entry["llm_ids"] = sorted(llm_ids)
            entry["recovered_ids"] = sorted(recovered_ids)
            entry["agree"] = sorted(llm_ids & recovered_ids)
            entry["llm_only"] = sorted(llm_ids - recovered_ids)       # LLM picked it, hand-edit dropped it
            entry["kept_only"] = sorted(recovered_ids - llm_ids)      # kept/added by hand, LLM didn't pick it
            entry["edited_wording"] = edited
            entry["unmatched_text"] = unmatched                      # couldn't attribute to any real bullet

        positions_report.append(entry)

    return {
        "job_id": job_id, "title": job.get("title"), "company": job.get("company"),
        "tex_path": str(tex_path), "llm_error": llm_error, "positions": positions_report,
    }


def aggregate(reports: list):
    placement_total = placement_agree = 0
    inter = union_llm = union_kept = 0  # pooled, not averaged -- small per-position counts make per-position ratios noisy
    by_employer = defaultdict(lambda: {"inter": 0, "llm": 0, "kept": 0, "jobs": 0})
    edited_count = unmatched_count = 0

    for r in reports:
        if r.get("error") or r.get("llm_error"):
            continue
        for p in r["positions"]:
            if p["final_placement"] == "not_found":
                continue
            placement_total += 1
            if p["final_placement"] == p["llm_placement"]:
                placement_agree += 1
            if "llm_ids" in p:
                a, l, k = len(p["agree"]), len(p["llm_ids"]), len(p["recovered_ids"])
                inter += a; union_llm += l; union_kept += k
                e = by_employer[p["employer"]]
                e["inter"] += a; e["llm"] += l; e["kept"] += k; e["jobs"] += 1
                edited_count += len(p["edited_wording"])
                unmatched_count += len(p["unmatched_text"])

    def ratio(n, d):
        return round(n / d, 3) if d else None

    return {
        "jobs_evaluated": sum(1 for r in reports if not r.get("error") and not r.get("llm_error")),
        "jobs_skipped": sum(1 for r in reports if r.get("error") or r.get("llm_error")),
        "placement_agreement": ratio(placement_agree, placement_total),
        "placement_compared": placement_total,
        "bullet_precision": ratio(inter, union_llm),   # of what the LLM picked, how much Richard actually kept
        "bullet_recall": ratio(inter, union_kept),     # of what Richard kept, how much the LLM had picked
        "bullet_jaccard": ratio(inter, union_llm + union_kept - inter),
        "hand_edited_bullets": edited_count,
        "unattributed_bullet_text": unmatched_count,
        "by_employer": {
            emp: {"recall": ratio(v["inter"], v["kept"]), "precision": ratio(v["inter"], v["llm"]), "n_positions": v["jobs"]}
            for emp, v in sorted(by_employer.items())
        },
    }


def run_profile(profile_id: str):
    profile_mod.set_active_profile(profile_id)
    conn = __import__("db").connect_db()
    job_ids = [row[0] for row in conn.execute(
        "SELECT id FROM jobs_full WHERE cv_tex_path IS NOT NULL AND cv_tex_path != '' ORDER BY cv_generated_at"
    )]
    conn.close()

    bullets = cv_bank.build_bullet_store()
    timeline = cv_bank.build_position_timeline(bullets)
    reports = [eval_job(jid, timeline, bullets) for jid in job_ids]
    return reports


def print_report(profile_id: str, reports: list, stats: dict):
    skipped_note = f", {stats['jobs_skipped']} skipped" if stats["jobs_skipped"] else ""
    print(f"\n{'='*70}\n{profile_id} -- {stats['jobs_evaluated']} CVs evaluated{skipped_note}\n{'='*70}")
    if stats["jobs_evaluated"] == 0:
        for r in reports:
            print(f"  SKIPPED [{r['job_id']}] {r.get('title')}: {r.get('error') or r.get('llm_error')}")
        return

    print(f"Placement agreement (full vs earlier):  {stats['placement_agreement']:.0%}"
          f"  ({stats['placement_compared']} positions compared)")
    print(f"Bullet selection -- precision: {stats['bullet_precision']:.0%}  "
          f"recall: {stats['bullet_recall']:.0%}  jaccard: {stats['bullet_jaccard']:.0%}")
    print(f"Hand-edited wording on a kept bullet: {stats['hand_edited_bullets']}   "
          f"Unattributed bullet text (not found in the bank): {stats['unattributed_bullet_text']}")

    print("\nBy employer (recall = of what was kept, how much the LLM had also picked):")
    for emp, v in stats["by_employer"].items():
        if v["n_positions"]:
            print(f"  {emp:35s} recall={v['recall']:.0%}  precision={v['precision']:.0%}  (n={v['n_positions']})")

    print("\nPer job:")
    for r in reports:
        if r.get("error") or r.get("llm_error"):
            print(f"  SKIPPED [{r['job_id']}] {r.get('title')}: {r.get('error') or r.get('llm_error')}")
            continue
        mism = [p for p in r["positions"] if p["final_placement"] != "not_found"
                and (p["final_placement"] != p["llm_placement"] or p.get("llm_only") or p.get("kept_only"))]
        tag = "exact match" if not mism else f"{len(mism)} position(s) differ"
        print(f"  [{r['job_id']}] {r['company']} -- {r['title']}: {tag}")
        for p in mism:
            if p["final_placement"] != p["llm_placement"]:
                print(f"      {p['employer']} ({p['period']}): kept as {p['final_placement']!r}, "
                      f"LLM would place it {p['llm_placement']!r}")
            else:
                if p.get("llm_only"):
                    print(f"      {p['employer']} ({p['period']}): LLM picked but not kept -> {p['llm_only']}")
                if p.get("kept_only"):
                    print(f"      {p['employer']} ({p['period']}): kept but LLM didn't pick -> {p['kept_only']}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", nargs="*", default=["RICHARD-EN-01", "RICHARD-DE-01"])
    ap.add_argument("--json", help="also write the full per-job detail to this path")
    args = ap.parse_args()

    original_profile = profile_mod.active_profile_id()
    all_results = {}
    try:
        for pid in args.profile:
            reports = run_profile(pid)
            stats = aggregate(reports)
            all_results[pid] = {"stats": stats, "jobs": reports}
            print_report(pid, reports, stats)
    finally:
        if original_profile:
            profile_mod.set_active_profile(original_profile)

    if args.json:
        Path(args.json).write_text(json.dumps(all_results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nFull detail written to {args.json}")


if __name__ == "__main__":
    sys.exit(main())
