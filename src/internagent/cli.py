"""`agent` command line. Nothing here submits applications or sends messages."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from . import config as C
from . import pipeline, prepare, sheets, web
from .db import DB
from .dedup import upsert
from .ingest import email_alerts, paste
from .llm import LLM, BudgetExceeded

app = typer.Typer(add_completion=False, help="Internship discovery, ranking and application-prep agent.")
con = Console()


def _ctx():
    cfg = C.load()
    db = DB(cfg.db_path)
    llm = LLM(cfg.settings, db)
    llm.on_wait = lambda msg: con.print(f"[dim]{msg}[/]")
    return cfg, db, llm


@app.command()
def init():
    """Create config files from the examples (won't overwrite)."""
    for name in ("settings", "profile", "sheet_map"):
        src, dst = C.ROOT / "config" / f"{name}.example.yaml", C.ROOT / "config" / f"{name}.yaml"
        if not dst.exists():
            dst.write_text(src.read_text())
            con.print(f"created {dst}")
    (C.ROOT / "inbox" / "emails").mkdir(parents=True, exist_ok=True)
    con.print("Next: edit config/profile.yaml (confirm every evidence tier) and config/settings.yaml.")


@app.command()
def run(no_gmail: bool = False, no_ats: bool = False, no_sync: bool = False, limit: int = 40):
    """Full pipeline: fetch -> dedup -> prefilter -> extract -> score -> explain -> (sheet sync)."""
    cfg, db, llm = _ctx()
    db.backup()
    st = pipeline.RunStats()
    raws = pipeline.fetch_all(cfg, db, st, use_gmail=not no_gmail, use_ats=not no_ats)
    pipeline.ingest(cfg, db, raws, st)
    pipeline.assess_pending(cfg, db, llm, st, limit=limit)
    if cfg.settings.get("sheets", {}).get("enabled") and not no_sync:
        try:
            res = sheets.sync(db, cfg.settings, cfg.sheet_map(), dry_run=False)
            con.print(f"sheet: {res}")
        except Exception as e:
            st.errors.append(f"sheet: {e}")
    con.print(f"fetched {st.fetched} | new {st.new} | filtered {st.filtered} | needs JD {st.needs_jd} | assessed {st.assessed} | llm {llm.last_label or ('rules-only (' + llm.unavailable_reason + ')' if not llm.usable() else 'not used')}")
    for e in st.errors:
        con.print(f"[yellow]! {e}[/]")
    top(n=10)


@app.command()
def add(url: str, jd_file: Optional[Path] = typer.Option(None, help="Text file with the JD; omit to paste via stdin"),
        title: str = "", company: str = "", location: str = "", assess: bool = True):
    """Add a job you found: URL + JD text you copied. Assesses immediately."""
    cfg, db, llm = _ctx()
    jd = jd_file.read_text() if jd_file else (sys.stdin.read() if not sys.stdin.isatty() else typer.edit("") or "")
    job_id, new = upsert(db, paste.from_paste(url, jd, title, company, location))
    con.print(f"{'added' if new else 'already known'}: {job_id}")
    if assess and jd.strip():
        db.update_job(job_id, posting_json=None, status="new")
        try:
            pipeline.assess_job(cfg, db, llm, job_id)
        except BudgetExceeded as e:
            con.print(f"[yellow]{e}[/] The job is saved and will be assessed on the next `agent run`.")
            return
        show(job_id)


@app.command("add-jd")
def add_jd(job_id: str, jd_file: Path):
    """Attach the full JD to a stub from an alert email, then assess it."""
    cfg, db, llm = _ctx()
    job = db.job(job_id)
    if not job:
        raise typer.BadParameter("unknown or ambiguous job id")
    db.update_job(job["job_id"], jd_text=jd_file.read_text(), jd_status="full", status="new", posting_json=None)
    try:
        pipeline.assess_job(cfg, db, llm, job["job_id"])
    except BudgetExceeded as e:
        con.print(f"[yellow]{e}[/] The JD is saved and will be assessed on the next `agent run`.")
        return
    show(job["job_id"])


@app.command()
def top(n: int = 15, priority: Optional[str] = None):
    """Ranked list of assessed jobs."""
    db = DB(C.load().db_path)
    rows = db.q("""SELECT j.job_id, j.company, j.title, j.source, a.score, a.priority, a.eligibility
                   FROM jobs j JOIN assessments a ON a.id = (SELECT MAX(id) FROM assessments WHERE job_id=j.job_id)
                   ORDER BY a.score DESC""")
    t = Table("id", "score", "priority", "elig", "company", "role", "src")
    for r in rows:
        if priority and r["priority"].lower() != priority.lower():
            continue
        t.add_row(r["job_id"][:8], f"{r['score']:.0f}", r["priority"], r["eligibility"], r["company"][:22], r["title"][:40], r["source"])
        n -= 1
        if n == 0:
            break
    con.print(t)
    stubs = db.q("SELECT COUNT(*) c FROM jobs WHERE status='needs_jd'")[0]["c"]
    if stubs:
        con.print(f"{stubs} alert stubs need a JD: `agent needs-jd`")


@app.command("needs-jd")
def needs_jd():
    """Stubs from alert emails that passed the prefilter: open the link, copy the JD, run add-jd."""
    db = DB(C.load().db_path)
    for r in db.q("SELECT job_id, company, title, canonical_url FROM jobs WHERE status='needs_jd' ORDER BY first_seen DESC"):
        con.print(f"{r['job_id'][:8]}  {r['company'][:24]:24}  {r['title'][:45]:45}  {r['canonical_url']}")


@app.command()
def show(job_id: str):
    """Full assessment for one job."""
    db = DB(C.load().db_path)
    job = db.job(job_id)
    if not job:
        raise typer.BadParameter("unknown or ambiguous job id")
    a = db.latest_assessment(job["job_id"])
    con.rule(f"{job['company']} - {job['title']}")
    con.print(job["canonical_url"] or "")
    if not a:
        con.print(f"status: {job['status']}")
        return
    r = a.get("rationale") or {}
    con.print(f"[bold]{a['score']:.0f}/100  {a['priority']}[/]  eligibility: {a['eligibility']}  resume: {a.get('resume_id')}")
    for g in a["gates"]:
        con.print(f"  gate {g['gate']:9} {g['status']:10} {g['reason']}")
    con.print("subscores: " + ", ".join(f"{k} {v:.2f}" for k, v in a["subscores"].items()))
    con.print(f"strengths: {', '.join(r.get('strengths', []))}")
    con.print(f"missing: {', '.join(a.get('missing', []))}")
    if r:
        con.print(f"why: {r.get('why_apply')}\nred flags: {', '.join(r.get('red_flags', []))}\nnext: {r.get('next_action')}")


@app.command("prepare")
def prepare_cmd(job_id: str, export: bool = typer.Option(False, "--export", help="Write a prompt file to paste into Claude chat (no LLM call, free)")):
    """Draft a cover letter with evidence-tagged sentences + verification, or --export a prompt for chat. You review and send it yourself."""
    cfg, db, llm = _ctx()
    job = db.job(job_id)
    if not job:
        raise typer.BadParameter("unknown or ambiguous job id")
    if export:
        path = prepare.export_prompt(db, job["job_id"], cfg.profile, cfg.data_dir / "drafts")
        con.print(f"prompt written: {path}\nPaste its contents into Claude chat, then check every [E#] tag against profile.yaml before using the letter.")
        return
    if not llm.usable():
        raise typer.BadParameter(f"No LLM available ({llm.unavailable_reason}). Use `agent prepare {job_id[:8]} --export` and paste the prompt into Claude chat.")
    path, ok = prepare.cover_letter(llm, db, job["job_id"], cfg.profile, cfg.data_dir / "drafts")
    con.print(f"{'verified' if ok else '[red]BLOCKED[/] (unsupported claims listed at the bottom)'}: {path}")


@app.command()
def mark(job_id: str, event: str, note: str = ""):
    """Record progress: shortlisted | applied | oa | interview | offer | rejected | withdrawn | skip."""
    db = DB(C.load().db_path)
    job = db.job(job_id)
    if not job:
        raise typer.BadParameter("unknown or ambiguous job id")
    db.add_event(job["job_id"], event, note)
    con.print(f"{job['company']} - {job['title']}: {event}")


@app.command()
def rescore():
    """Recompute all scores after editing profile.yaml / weights.yaml (no LLM calls)."""
    cfg = C.load()
    con.print(f"rescored {pipeline.rescore_all(cfg, DB(cfg.db_path))} jobs")


@app.command()
def funnel():
    """Counts by stage and by channel."""
    db = DB(C.load().db_path)
    for r in db.q("SELECT status, COUNT(*) c FROM jobs GROUP BY status ORDER BY c DESC"):
        con.print(f"{r['status']:14} {r['c']}")
    for r in db.q("SELECT event, COUNT(DISTINCT job_id) c FROM application_events GROUP BY event"):
        con.print(f"event {r['event']:10} {r['c']}")
    con.print(f"month spend ${db.month_cost():.2f}")


@app.command("web")
def web_cmd(port: int = 8765):
    """Local dashboard: review assessed jobs and track which you shortlisted or applied to."""
    web.serve(C.load().db_path, port)


@app.command("sheet-inspect")
def sheet_inspect():
    """Read your Sheet's header + 3 rows (read-only) to fill in config/sheet_map.yaml."""
    cfg = C.load()
    _, ws = sheets.open_ws(cfg.settings)
    con.print_json(json.dumps(sheets.inspect(ws)))


@app.command("sheet-sync")
def sheet_sync(write: bool = typer.Option(False, help="Actually write. Default is a dry run.")):
    """Sync to your Sheet. Dry run by default; backs up the spreadsheet before the first write each day."""
    cfg = C.load()
    con.print(sheets.sync(DB(cfg.db_path), cfg.settings, cfg.sheet_map(), dry_run=not write))


@app.command("gmail-auth")
def gmail_auth():
    """One-time browser sign-in granting READ-ONLY Gmail access."""
    g = C.load().settings["gmail"]
    email_alerts.gmail_service(C.expand(g["credentials_file"]), C.expand(g["token_file"]), interactive=True)
    con.print("Gmail connected (read-only). Set gmail.enabled: true in settings.yaml.")


@app.command("email-test")
def email_test(eml: list[Path]):
    """Parse exported alert emails and print what was found (use to validate parsers on real alerts)."""
    for r in email_alerts.from_eml_files(eml):
        con.print(f"{r.source:11} {r.source_job_id or '':14} {r.title[:40]:40} | {r.company[:25]:25} | {r.location}")


if __name__ == "__main__":
    app()
