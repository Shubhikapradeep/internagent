"""Three-layer dedup: source id -> canonical URL -> fingerprint (+ fuzzy, flag only)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from rapidfuzz import fuzz

from .db import DB
from .models import RawJob
from .normalize import canonical_url, fingerprint, norm_company, norm_title, primary_city, source_id_from_url

FUZZY_THRESHOLD = 92
FUZZY_WINDOW_DAYS = 45


def upsert(db: DB, raw: RawJob) -> tuple[str, bool]:
    """Insert or merge a raw job. Returns (job_id, is_new)."""
    curl = canonical_url(raw.url)
    src, sid = raw.source, raw.source_job_id
    if not sid and (parsed := source_id_from_url(raw.url)):
        src, sid = parsed
    fp = fingerprint(raw.company, raw.title, raw.location) if raw.company and raw.title else None

    existing = None
    if sid:
        rows = db.q("SELECT job_id FROM jobs WHERE source=? AND source_job_id=?", [src, sid])
        existing = rows[0]["job_id"] if rows else None
    if not existing and curl:
        rows = db.q("SELECT job_id FROM jobs WHERE canonical_url=?", [curl])
        existing = rows[0]["job_id"] if rows else None
    if not existing and fp:
        rows = db.q("SELECT job_id FROM jobs WHERE fingerprint=?", [fp])
        existing = rows[0]["job_id"] if rows else None

    if existing:
        db.add_sighting(existing, raw.channel, raw.source, raw.raw_ref)
        row = db.job(existing)
        # Upgrade a stub when a full JD arrives
        if raw.jd_text and row and not row["jd_text"]:
            db.update_job(existing, jd_text=raw.jd_text, jd_status="full", status="new")
        return existing, False

    job_id = db.insert_job(
        source=src, source_job_id=sid, canonical_url=curl or None, fingerprint=fp,
        title=raw.title, company=raw.company, location=raw.location, stipend_text=raw.stipend_text,
        jd_text=raw.jd_text, jd_status="full" if raw.jd_text else "stub",
    )
    db.add_sighting(job_id, raw.channel, raw.source, raw.raw_ref)
    if fp:
        _flag_probable_dup(db, job_id, raw)
    return job_id, True


def _flag_probable_dup(db: DB, job_id: str, raw: RawJob) -> None:
    """Cross-source near-duplicates are flagged for one-tap confirmation, never auto-merged."""
    since = (datetime.now(timezone.utc) - timedelta(days=FUZZY_WINDOW_DAYS)).isoformat()
    me_company, me_title, me_city = norm_company(raw.company), norm_title(raw.title), primary_city(raw.location)
    for r in db.q("SELECT job_id, company, title, location FROM jobs WHERE job_id<>? AND first_seen>=?", [job_id, since]):
        if norm_company(r["company"]) != me_company:
            continue
        if primary_city(r["location"]) not in (me_city, "") and me_city:
            continue
        if fuzz.token_set_ratio(me_title, norm_title(r["title"])) >= FUZZY_THRESHOLD:
            db.update_job(job_id, probable_dup_of=r["job_id"])
            return
