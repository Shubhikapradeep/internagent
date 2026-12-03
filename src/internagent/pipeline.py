"""The fixed pipeline: fetch -> dedup -> prefilter -> extract -> gates -> score -> explain -> store."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
from dataclasses import dataclass, field
from typing import Any

import yaml

from . import eligibility, explain, extract, heuristic, score
from .config import Config, expand
from .db import DB, now
from .dedup import upsert
from .ingest import ats, email_alerts, paste
from .llm import LLM, BudgetExceeded, LLMUnavailable
from .models import Assessment, JobPosting, RawJob

log = logging.getLogger(__name__)


@dataclass
class RunStats:
    fetched: int = 0
    new: int = 0
    filtered: int = 0
    needs_jd: int = 0
    assessed: int = 0
    errors: list[str] = field(default_factory=list)


def profile_version(profile: dict[str, Any], weights: dict[str, Any]) -> str:
    return hashlib.sha1(yaml.safe_dump([profile, weights], sort_keys=True).encode()).hexdigest()[:8]


def _contains_word(term: str, text: str) -> bool:
    """Whole-word match, so 'intern' does not match 'International'."""
    return re.search(rf"(?<![a-z0-9]){re.escape(term.strip().lower())}(?![a-z0-9])", text) is not None


_PLACE_SPLIT = re.compile(r"[,;|/()\n]|\s[-\u2013\u2014]\s")
_REMOTE_FILLER = {"remote", "hybrid", "remote-friendly", "travel-required", "work from home", "wfh"}


def location_allowed(location: str, cfg: dict[str, Any]) -> bool:
    """India locations always pass. Remote passes only when no specific non-India place is named.

    Whether a remote job outside India actually accepts international applicants is decided later,
    from the job description, by the location gate in eligibility.py.
    """
    loc = location.lower()
    if not loc.strip():
        return True
    if any(_contains_word(place, loc) for place in cfg.get("locations", [])):
        return True
    open_terms = {t.lower() for t in cfg.get("remote_open_terms", [])}
    named_places = [part.strip() for part in _PLACE_SPLIT.split(loc) if part.strip() and part.strip() not in _REMOTE_FILLER]
    is_remote_or_open = "remote" in loc or any(_contains_word(t, loc) for t in open_terms)
    return is_remote_or_open and all(place in open_terms for place in named_places)


def passes_prefilter(title: str, location: str, cfg: dict[str, Any]) -> bool:
    t = title.lower()
    if any(_contains_word(x, t) for x in cfg.get("title_exclude", [])):
        return False
    if not any(_contains_word(x, t) for x in cfg.get("title_include", [])):
        return False
    role_terms = cfg.get("title_role_include", [])
    if role_terms and not any(_contains_word(x, t) for x in role_terms):
        return False
    return location_allowed(location, cfg)


# ---------------- fetch ----------------

def fetch_all(cfg: Config, db: DB, stats: RunStats, use_gmail: bool = True, use_ats: bool = True) -> list[tuple[RawJob, bool]]:
    raws: list[tuple[RawJob, bool]] = []   # (raw, skip_prefilter)
    inbox = expand("inbox")
    inbox.mkdir(exist_ok=True)
    for p, raw in paste.from_inbox(inbox):
        raws.append((raw, True))
        done = inbox / "done"
        done.mkdir(exist_ok=True)
        shutil.move(str(p), done / p.name)
    for p in sorted((inbox / "emails").glob("*.eml")) if (inbox / "emails").exists() else []:
        raws += [(r, False) for r in email_alerts.from_eml_files([p])]
        (inbox / "emails" / "done").mkdir(exist_ok=True)
        shutil.move(str(p), inbox / "emails" / "done" / p.name)
    g = cfg.settings.get("gmail", {})
    if use_gmail and g.get("enabled"):
        try:
            svc = email_alerts.gmail_service(expand(g["credentials_file"]), expand(g["token_file"]))
            seen = {r["message_id"] for r in db.q("SELECT message_id FROM processed_emails")}
            jobs, ids = email_alerts.from_gmail(svc, g["query"], seen)
            raws += [(r, False) for r in jobs]
            for mid in ids:
                n = sum(1 for r in jobs if r.raw_ref == f"gmail:{mid}")
                db.x("INSERT OR IGNORE INTO processed_emails VALUES (?,?,?)", [mid, now(), n])
                if n == 0:
                    stats.errors.append(f"gmail:{mid} parsed 0 jobs - save it as a fixture if it was a job alert")
        except Exception as e:
            stats.errors.append(f"gmail: {e}")
    if use_ats and cfg.settings.get("ats", {}).get("enabled", True):
        for c in cfg.companies:
            try:
                raws += [(r, False) for r in ats.fetch_company(c)]
            except Exception as e:
                stats.errors.append(f"ats {c.get('name')}: {e}")
    stats.fetched = len(raws)
    return raws


def ingest(cfg: Config, db: DB, raws: list[tuple[RawJob, bool]], stats: RunStats) -> None:
    pf = cfg.settings.get("prefilter", {})
    for raw, skip_pf in raws:
        job_id, is_new = upsert(db, raw)
        if not is_new:
            continue
        stats.new += 1
        if not skip_pf and not passes_prefilter(raw.title, raw.location, pf):
            db.update_job(job_id, status="filtered")
            stats.filtered += 1
        elif not raw.jd_text:
            db.update_job(job_id, status="needs_jd")
            stats.needs_jd += 1


# ---------------- assess ----------------

def _extract_posting(llm: LLM, job: Any, profile: dict[str, Any]) -> tuple[JobPosting, str]:
    """LLM extraction when one is usable, otherwise rules. Returns (posting, extractor label)."""
    title, company, location, jd = job["title"], job["company"], job["location"], job["jd_text"]
    if llm.usable():
        try:
            posting, _dropped = extract.extract(llm, title, company, location, jd)
            return posting, llm.last_label
        except LLMUnavailable:
            pass                                   # llm.unavailable_reason is set; fall through to rules
        except ValueError as e:                    # small local models sometimes fail the schema twice
            log.warning("LLM extraction failed for %s (%s); using rules-only extraction", job["job_id"][:8], e)
            return _heuristic(title, company, location, jd, profile)
    log.warning("No LLM available (%s); using rules-only extraction", llm.unavailable_reason)
    return _heuristic(title, company, location, jd, profile)


def _heuristic(title: str, company: str, location: str, jd: str, profile: dict[str, Any]) -> tuple[JobPosting, str]:
    posting = heuristic.extract(title, company, location, jd, profile)
    posting, _ = extract.ground(posting, jd)
    return posting, "rules-only"


def assess_job(cfg: Config, db: DB, llm: LLM, job_id: str, use_llm_rationale: bool = True) -> Assessment:
    job = db.job(job_id)
    extractor = ""
    if job["posting_json"]:
        posting = JobPosting.model_validate_json(job["posting_json"])
    else:
        posting, extractor = _extract_posting(llm, job, cfg.profile)
        db.update_job(job_id, posting_json=posting.model_dump_json(), status="extracted",
                      title=job["title"] or posting.title, company=job["company"] or posting.company)
    prof, w = cfg.profile, cfg.weights
    score.group_alternatives(posting, job["jd_text"], prof.get("skill_aliases", {}))
    db.update_job(job_id, posting_json=posting.model_dump_json())
    gates = eligibility.gates(posting, job["jd_text"], prof)
    elig = eligibility.overall(gates)
    matches, missing, _unknown = score.match_skills(posting, prof)
    cluster, _ = score.role_cluster(posting.title or job["title"], prof)
    resume_id = score.pick_resume(cluster, matches, prof)
    sub = score.subscores(posting, matches, prof, "")
    rat = None
    if use_llm_rationale and elig != eligibility.E.ineligible and llm.usable():
        try:
            rat = explain.rationale(llm, posting, matches, missing, gates, sub, resume_id, prof)
            sub = score.subscores(posting, matches, prof, "", learning_0_4=rat.learning_value)
        except LLMUnavailable:
            rat = None                             # keep the rules-based learning estimate
        except ValueError as e:
            log.warning("LLM rationale failed for %s (%s); skipping rationale", job_id[:8], e)
    sc, pr = score.total(sub, posting, elig, w)
    rules_only = extractor == "rules-only"
    a = Assessment(job_id=job["job_id"], score=sc, priority=pr, eligibility=elig, gates=gates, subscores=sub,
                   matches=matches, missing=missing, rationale=rat, resume_id=resume_id,
                   profile_version=profile_version(prof, w),
                   prompt_version=heuristic.PROMPT_VERSION if rules_only else f"{extract.PROMPT_VERSION}+{explain.PROMPT_VERSION}",
                   model="rules-only" if rules_only else (llm.last_label or f"{llm.small}+{llm.mid}"))
    db.save_assessment(a)
    db.update_job(job_id, status="assessed")
    return a


def assess_pending(cfg: Config, db: DB, llm: LLM, stats: RunStats, limit: int = 40) -> None:
    rows = db.q("SELECT job_id FROM jobs WHERE jd_status='full' AND status IN ('new','extracted') ORDER BY first_seen LIMIT ?", [limit])
    for i, r in enumerate(rows):
        try:
            assess_job(cfg, db, llm, r["job_id"])
            stats.assessed += 1
        except BudgetExceeded as e:
            # Not an error in the job: it stays 'new'/'extracted' and is picked up by the next run.
            stats.errors.append(f"{e} ({len(rows) - i} job(s) carried over)")
            break
        except Exception as e:
            db.update_job(r["job_id"], status="needs_review")
            stats.errors.append(f"{r['job_id']}: {e}")


def rescore_all(cfg: Config, db: DB) -> int:
    """Recompute scores from stored postings + stored learning ratings (no LLM calls)."""
    n = 0
    for r in db.q("SELECT job_id, posting_json, jd_text FROM jobs WHERE posting_json IS NOT NULL"):
        prev = db.latest_assessment(r["job_id"]) or {}
        posting = JobPosting.model_validate_json(r["posting_json"])
        score.group_alternatives(posting, r["jd_text"], cfg.profile.get("skill_aliases", {}))
        gates = eligibility.gates(posting, r["jd_text"], cfg.profile)
        elig = eligibility.overall(gates)
        matches, missing, _ = score.match_skills(posting, cfg.profile)
        lv = (prev.get("rationale") or {}).get("learning_value")
        sub = score.subscores(posting, matches, cfg.profile, "", learning_0_4=lv)
        sc, pr = score.total(sub, posting, elig, cfg.weights)
        cluster, _ = score.role_cluster(posting.title, cfg.profile)
        a = Assessment(job_id=r["job_id"], score=sc, priority=pr, eligibility=elig, gates=gates, subscores=sub,
                       matches=matches, missing=missing, rationale=prev.get("rationale"),
                       resume_id=score.pick_resume(cluster, matches, cfg.profile),
                       profile_version=profile_version(cfg.profile, cfg.weights), prompt_version=prev.get("prompt_version", ""),
                       model=prev.get("model", ""))
        db.save_assessment(a)
        n += 1
    return n
