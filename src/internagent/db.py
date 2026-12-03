"""SQLite store: the source of truth. The Google Sheet is a view rebuilt from here."""
from __future__ import annotations

import json
import shutil
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS jobs (
  job_id TEXT PRIMARY KEY,
  source TEXT, source_job_id TEXT, canonical_url TEXT, fingerprint TEXT,
  title TEXT, company TEXT, location TEXT, stipend_text TEXT,
  jd_text TEXT DEFAULT '', jd_status TEXT DEFAULT 'stub',   -- stub | full
  status TEXT DEFAULT 'new',          -- new | filtered | needs_jd | extracted | assessed | needs_review | error
  posting_json TEXT,                  -- JobPosting from P1
  probable_dup_of TEXT,
  first_seen TEXT, last_seen TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_jobs_src ON jobs(source, source_job_id) WHERE source_job_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_jobs_url ON jobs(canonical_url);
CREATE INDEX IF NOT EXISTS ix_jobs_fp ON jobs(fingerprint);

CREATE TABLE IF NOT EXISTS job_sightings (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, channel TEXT, source TEXT, raw_ref TEXT, seen_at TEXT
);
CREATE TABLE IF NOT EXISTS assessments (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, created_at TEXT,
  score REAL, priority TEXT, eligibility TEXT, profile_version TEXT, prompt_version TEXT, model TEXT,
  body_json TEXT
);
CREATE TABLE IF NOT EXISTS documents (
  doc_id TEXT PRIMARY KEY, job_id TEXT, kind TEXT, path TEXT, status TEXT, created_at TEXT, verify_json TEXT
);
CREATE TABLE IF NOT EXISTS application_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, event TEXT, at TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, stage TEXT, started TEXT, ended TEXT, ok INTEGER,
  error TEXT, model TEXT, tokens_in INTEGER DEFAULT 0, tokens_out INTEGER DEFAULT 0, cost_usd REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS processed_emails (
  message_id TEXT PRIMARY KEY, processed_at TEXT, jobs_found INTEGER
);
CREATE TABLE IF NOT EXISTS sheet_sync (
  job_id TEXT PRIMARY KEY, last_pushed_hash TEXT, last_status TEXT
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DB:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    # ---- generic helpers ----
    def q(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, tuple(args)).fetchall()

    def x(self, sql: str, args: Iterable[Any] = ()) -> None:
        self.conn.execute(sql, tuple(args))
        self.conn.commit()

    def backup(self) -> Path:
        dest = self.path.with_name(f"agent-{datetime.now():%Y%m%d}.db.bak")
        if not dest.exists():
            self.conn.commit()
            shutil.copy2(self.path, dest)
        return dest

    # ---- jobs ----
    def insert_job(self, **f: Any) -> str:
        job_id = f.pop("job_id", None) or uuid.uuid4().hex[:12]
        ts = now()
        cols = ["job_id", "first_seen", "last_seen", *f.keys()]
        vals = [job_id, ts, ts, *f.values()]
        self.x(f"INSERT INTO jobs ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)
        return job_id

    def update_job(self, job_id: str, **f: Any) -> None:
        if not f:
            return
        sets = ",".join(f"{k}=?" for k in f)
        self.x(f"UPDATE jobs SET {sets} WHERE job_id=?", [*f.values(), job_id])

    def job(self, job_id: str) -> sqlite3.Row | None:
        rows = self.q("SELECT * FROM jobs WHERE job_id=? OR job_id LIKE ?", [job_id, f"{job_id}%"])
        return rows[0] if len(rows) == 1 else None

    def add_sighting(self, job_id: str, channel: str, source: str, raw_ref: str) -> None:
        self.x("INSERT INTO job_sightings (job_id, channel, source, raw_ref, seen_at) VALUES (?,?,?,?,?)",
               [job_id, channel, source, raw_ref, now()])
        self.x("UPDATE jobs SET last_seen=? WHERE job_id=?", [now(), job_id])

    # ---- assessments ----
    def save_assessment(self, a: Any) -> None:
        self.x("INSERT INTO assessments (job_id, created_at, score, priority, eligibility, profile_version, prompt_version, model, body_json)"
               " VALUES (?,?,?,?,?,?,?,?,?)",
               [a.job_id, now(), a.score, a.priority, a.eligibility.value, a.profile_version, a.prompt_version, a.model, a.model_dump_json()])

    def latest_assessment(self, job_id: str) -> dict | None:
        rows = self.q("SELECT body_json FROM assessments WHERE job_id=? ORDER BY id DESC LIMIT 1", [job_id])
        return json.loads(rows[0]["body_json"]) if rows else None

    # ---- events ----
    def add_event(self, job_id: str, event: str, note: str = "") -> None:
        self.x("INSERT INTO application_events (job_id, event, at, note) VALUES (?,?,?,?)", [job_id, event, now(), note])

    # ---- runs / cost ----
    def log_run(self, stage: str, ok: bool, error: str = "", model: str = "", tin: int = 0, tout: int = 0, cost: float = 0.0) -> None:
        ts = now()
        self.x("INSERT INTO runs (stage, started, ended, ok, error, model, tokens_in, tokens_out, cost_usd) VALUES (?,?,?,?,?,?,?,?,?)",
               [stage, ts, ts, int(ok), error[:500], model, tin, tout, cost])

    def month_cost(self) -> float:
        ym = datetime.now(timezone.utc).strftime("%Y-%m")
        r = self.q("SELECT COALESCE(SUM(cost_usd),0) c FROM runs WHERE substr(started,1,7)=?", [ym])
        return float(r[0]["c"])
