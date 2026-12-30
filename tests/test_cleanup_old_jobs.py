"""cleanup_old_jobs() must check cv_status/notes protection across EVERY
profile's own job_state.db, not just whichever one happens to be active --
jobs.db is one table shared by all profiles, so a job with a real, kept
CV under one profile has to survive even while an unrelated profile (with
no CV for that job at all) is the active one during cleanup.

Regression test for a real data-loss bug: this is exactly how several of
Richard's own past English CVs lost their underlying job posting while a
German profile was active -- see _protected_job_ids_all_profiles in
FindJobs.py."""
import sqlite3
from datetime import datetime, timedelta

import pytest

import db
import FindJobs
import profile

JOBS_SCHEMA = """
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL, source_type TEXT, ats TEXT, external_id TEXT,
    company TEXT, company_size INTEGER, title TEXT, location TEXT,
    city TEXT, country TEXT, region_group TEXT, language TEXT,
    international_flag INTEGER DEFAULT 0, recruiter_flag INTEGER DEFAULT 0,
    direct_company_flag INTEGER DEFAULT 0, url TEXT, date_posted TEXT,
    description TEXT, keywords_raw TEXT, normalized_text TEXT,
    created_at TEXT NOT NULL
);
"""

OLD = (datetime.utcnow() - timedelta(days=200)).strftime("%Y-%m-%dT%H:%M:%S")
RECENT = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S")


@pytest.fixture
def two_profiles(tmp_path, monkeypatch):
    """Two real profile directories under a fake PROFILES_DIR, each with
    its own job_state.db -- mirrors Richard's actual RICHARD-EN-01 /
    RICHARD-DE-01 setup, with DE-01 as the one active during cleanup."""
    profiles_dir = tmp_path / "profiles"
    en_dir, de_dir = profiles_dir / "EN-01", profiles_dir / "DE-01"
    en_dir.mkdir(parents=True)
    de_dir.mkdir(parents=True)
    for d in (en_dir, de_dir):
        sqlite3.connect(str(d / "job_state.db")).executescript(db.STATE_SCHEMA)
    monkeypatch.setattr(profile, "PROFILES_DIR", profiles_dir)
    monkeypatch.setattr(profile, "list_profiles", lambda: ["EN-01", "DE-01"])

    jobs_db = tmp_path / "jobs.db"
    sqlite3.connect(str(jobs_db)).executescript(JOBS_SCHEMA)
    monkeypatch.setattr(db, "DB_PATH", jobs_db)
    # Whichever profile is "active" during cleanup's own db.connect_db() call
    # shouldn't matter for the fix -- protection is checked across all of
    # them now, not just this one. DE-01 is deliberately the one with
    # nothing to do with the job in the first test below.
    monkeypatch.setattr(profile, "job_state_db_path", lambda: de_dir / "job_state.db")

    return {"jobs_db": jobs_db, "en_state": en_dir / "job_state.db", "de_state": de_dir / "job_state.db"}


def _insert_job(jobs_db, **cols):
    cols.setdefault("source", "test")
    cols.setdefault("created_at", OLD)
    conn = sqlite3.connect(str(jobs_db))
    keys = ",".join(cols)
    placeholders = ",".join("?" * len(cols))
    conn.execute(f"INSERT INTO jobs ({keys}) VALUES ({placeholders})", list(cols.values()))
    conn.commit()
    job_id = conn.execute("SELECT id FROM jobs ORDER BY id DESC LIMIT 1").fetchone()[0]
    conn.close()
    return job_id


def _job_exists(jobs_db, job_id) -> bool:
    row = sqlite3.connect(str(jobs_db)).execute("SELECT id FROM jobs WHERE id=?", (job_id,)).fetchone()
    return row is not None


def test_job_protected_under_inactive_profile_survives_cleanup(two_profiles):
    job_id = _insert_job(two_profiles["jobs_db"])
    en_conn = sqlite3.connect(str(two_profiles["en_state"]))
    en_conn.execute("INSERT INTO job_state (job_id, cv_status) VALUES (?, 'generated')", (job_id,))
    en_conn.commit()
    en_conn.close()
    # DE-01 (active during this cleanup run) has no job_state row for this job at all --
    # before the fix, that alone made it look safe to hard-delete.

    deleted = FindJobs.cleanup_old_jobs(days=30)

    assert deleted == 0
    assert _job_exists(two_profiles["jobs_db"], job_id), \
        "a job with a real, kept CV under another profile was deleted"


def test_job_protected_by_notes_under_inactive_profile_survives_cleanup(two_profiles):
    job_id = _insert_job(two_profiles["jobs_db"])
    en_conn = sqlite3.connect(str(two_profiles["en_state"]))
    en_conn.execute("INSERT INTO job_state (job_id, notes) VALUES (?, 'follow up next week')", (job_id,))
    en_conn.commit()
    en_conn.close()

    deleted = FindJobs.cleanup_old_jobs(days=30)

    assert deleted == 0
    assert _job_exists(two_profiles["jobs_db"], job_id)


def test_genuinely_stale_unprotected_job_is_still_deleted(two_profiles):
    job_id = _insert_job(two_profiles["jobs_db"])
    # No job_state row in either profile, and old -- this one really is safe to purge,
    # which is the behavior the fix must not have broken.

    deleted = FindJobs.cleanup_old_jobs(days=30)

    assert deleted == 1
    assert not _job_exists(two_profiles["jobs_db"], job_id)


def test_recent_unprotected_job_is_not_deleted(two_profiles):
    job_id = _insert_job(two_profiles["jobs_db"], created_at=RECENT)

    deleted = FindJobs.cleanup_old_jobs(days=30)

    assert deleted == 0
    assert _job_exists(two_profiles["jobs_db"], job_id)
