"""A local dashboard over the agent's database.

It never fetches or applies. The only thing it writes is your own progress (shortlisted, applied, hidden).
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from .db import DB

GATES = {"grad_year": "Graduation year", "degree": "Degree", "location": "Location",
         "deadline": "Deadline", "type": "Job type"}
MARKS = {"eligible": ("ok", "✓"), "unknown": ("warn", "?"), "ineligible": ("bad", "✕")}
SCORES = {"role": "Role fit", "skills": "Skills match", "learning": "Learning value", "experience": "Experience",
          "location": "Location", "stipend": "Stipend", "duration_type": "Duration and type", "credibility": "Credibility"}
TABS = {"inbox": "To review", "shortlist": "Shortlist", "applied": "Applied", "other": "Other internships", "out": "Ruled out"}
EMPTY = {"inbox": "Nothing waiting. Run agent run to look for new listings.",
         "shortlist": "Shortlist a job to keep it here.",
         "applied": "Jobs you mark as applied show up here.",
         "other": "No other internships found.",
         "out": "Nothing has been ruled out."}
EVENTS = {"shortlisted", "applied", "skip", "reset"}
INTERN = re.compile(r"\bintern(ship)?\b", re.I)
INDIA = re.compile(r"india|bengaluru|bangalore|hyderabad|gurugram|gurgaon|pune|mumbai|noida|delhi|chennai", re.I)

STYLE = """
:root{--bg:#f5f6f8;--panel:#fff;--ink:#14171f;--mute:#5f6676;--line:#e3e6ec;--accent:#3448c5;--soft:#eef0fc;
--ok:#16734a;--okbg:#e7f5ee;--warn:#8a5a00;--warnbg:#fdf3dc;--bad:#b02a20;--badbg:#fcebea}
@media(prefers-color-scheme:dark){:root{--bg:#0e1015;--panel:#171a22;--ink:#eceef4;--mute:#9aa2b4;--line:#272c38;
--accent:#8c9bff;--soft:#222742;--ok:#69d3a2;--okbg:#14291f;--warn:#f0c264;--warnbg:#2c2411;--bad:#ff938a;--badbg:#331a18}}
*{box-sizing:border-box}[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
height:100vh;display:flex;flex-direction:column}
header{background:var(--panel);border-bottom:1px solid var(--line);padding:14px 24px 0}
.top{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap}h1{font-size:18px;margin:0;letter-spacing:-.01em}
.mute{color:var(--mute)}.top .count{margin-left:auto}
nav{display:flex;gap:4px;margin-top:10px;overflow-x:auto}
nav button{background:none;border:0;border-bottom:2px solid transparent;color:var(--mute);font:inherit;padding:8px 12px;cursor:pointer;white-space:nowrap}
nav button[aria-selected=true]{color:var(--ink);border-color:var(--accent);font-weight:600}
nav b{display:inline-block;min-width:20px;margin-left:6px;padding:0 6px;border-radius:99px;background:var(--soft);color:var(--accent);font-size:12px}
main{flex:1;min-height:0;display:grid;grid-template-columns:minmax(300px,400px) 1fr}
aside{border-right:1px solid var(--line);background:var(--panel);display:flex;flex-direction:column;min-height:0}
.filters{display:flex;gap:8px;padding:12px;border-bottom:1px solid var(--line)}
input,select{font:inherit;color:inherit;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:7px 10px}
input{flex:1;min-width:0}.list{overflow-y:auto;flex:1}
.row{display:flex;gap:12px;align-items:center;width:100%;text-align:left;font:inherit;color:inherit;background:none;border:0;
border-bottom:1px solid var(--line);border-left:3px solid transparent;padding:12px 14px;cursor:pointer}
.row:hover{background:var(--bg)}.row[aria-current=true]{background:var(--soft);border-left-color:var(--accent)}
.num{width:40px;height:40px;border-radius:10px;display:grid;place-items:center;font-weight:700;border:1px solid var(--line);background:var(--panel);flex:none}
.txt{min-width:0;flex:1}.txt strong,.txt span{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.dot{width:8px;height:8px;border-radius:50%;flex:none;background:currentColor}
.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}
.empty{padding:28px 18px;color:var(--mute);text-align:center}
section{overflow-y:auto;padding:28px 32px 60px}article{max-width:720px;margin:0 auto}
h2{font-size:22px;line-height:1.3;margin:0 0 2px;letter-spacing:-.01em}
h3{font-size:12px;text-transform:uppercase;letter-spacing:.07em;color:var(--mute);margin:26px 0 8px}
.verdict{border-radius:10px;padding:12px 14px;margin:18px 0 0}
.verdict.ok{background:var(--okbg);color:var(--ink)}.verdict.warn{background:var(--warnbg);color:var(--ink)}
.verdict.bad{background:var(--badbg);color:var(--ink)}
.actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:16px}.actions form{margin:0}
.btn{display:inline-block;font:inherit;font-weight:600;border-radius:8px;padding:8px 14px;border:1px solid var(--line);
background:var(--panel);color:var(--ink);cursor:pointer;text-decoration:none}
.btn.main{background:var(--accent);border-color:var(--accent);color:var(--panel)}.btn:hover{filter:brightness(.96)}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:4px 16px}
.check{display:grid;grid-template-columns:20px 140px 1fr;gap:8px;padding:10px 0;border-bottom:1px solid var(--line)}
.check:last-child,.bar:last-child{border-bottom:0}
.bar{display:grid;grid-template-columns:140px 1fr 44px;gap:12px;align-items:center;padding:9px 0;border-bottom:1px solid var(--line)}
progress{width:100%;height:8px;appearance:none;border:0;border-radius:99px;overflow:hidden;background:var(--soft)}
progress::-webkit-progress-bar{background:var(--soft)}progress::-webkit-progress-value{background:var(--accent)}
progress::-moz-progress-bar{background:var(--accent)}.bar span:last-child{text-align:right;color:var(--mute)}
button:focus-visible,a:focus-visible,input:focus-visible,select:focus-visible{outline:2px solid var(--accent);outline-offset:-2px}
@media(max-width:760px){body{height:auto}main{display:block}.list{max-height:45vh}section{padding:20px 16px}
.check{grid-template-columns:20px 1fr}.check span:last-child{grid-column:2}.bar{grid-template-columns:110px 1fr 40px}}
"""

SCRIPT = """
const rows=[...document.querySelectorAll('.row')],tabs=[...document.querySelectorAll('nav button')];
const q=document.getElementById('q'),where=document.getElementById('where');
let tab=new URLSearchParams(location.hash.slice(1)).get('tab')||'inbox',current=null;
function visible(){return rows.filter(r=>!r.hidden)}
function pick(row){current=row;rows.forEach(r=>r.setAttribute('aria-current',r===row));
document.querySelectorAll('article').forEach(a=>a.hidden=!row||a.id!=='job-'+row.dataset.id);
document.getElementById('none').hidden=!!row}
function draw(){const text=q.value.trim().toLowerCase();
rows.forEach(r=>r.hidden=r.dataset.tab!==tab||(text&&!r.dataset.search.includes(text))||(where.value&&r.dataset.where!==where.value));
tabs.forEach(t=>t.setAttribute('aria-selected',t.dataset.tab===tab));
const shown=visible(),empty=document.getElementById('empty');empty.hidden=shown.length>0;
empty.textContent=text||where.value?'No jobs match these filters.':tabs.find(t=>t.dataset.tab===tab).dataset.empty;
pick(shown.includes(current)?current:shown[0]||null)}
tabs.forEach(t=>t.onclick=()=>{tab=t.dataset.tab;history.replaceState(null,'','#tab='+tab);draw()});
rows.forEach(r=>r.onclick=()=>pick(r));q.oninput=draw;where.onchange=draw;
document.addEventListener('keydown',e=>{if(e.key!=='ArrowDown'&&e.key!=='ArrowUp')return;if(e.target===where)return;
const s=visible();if(!s.length)return;e.preventDefault();
const i=Math.max(0,Math.min(s.length-1,s.indexOf(current)+(e.key==='ArrowDown'?1:-1)));pick(s[i]);s[i].scrollIntoView({block:'nearest'})});
if(!tabs.some(t=>t.dataset.tab===tab))tab='inbox';draw();
"""

CSP = ("default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'; "
       "script-src 'sha256-" + base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode() + "'")


def tab_for(eligibility: str, event: str | None) -> str:
    if event == "shortlisted":
        return "shortlist"
    if event in ("applied", "oa", "interview", "offer"):
        return "applied"
    if event in ("skip", "rejected", "withdrawn"):
        return "out"
    if eligibility is None:
        return "other"
    return "out" if eligibility == "ineligible" else "inbox"


def load_jobs(db: DB) -> list[dict]:
    """Assessed jobs, plus India internships the quick filter set aside (no score, no checks)."""
    rows = db.q("""SELECT j.job_id, j.company, j.title, j.location, j.canonical_url url, j.status, a.score, a.eligibility, a.body_json,
                          (SELECT event FROM application_events WHERE job_id=j.job_id ORDER BY id DESC LIMIT 1) event
                   FROM jobs j LEFT JOIN assessments a ON a.id = (SELECT MAX(id) FROM assessments WHERE job_id=j.job_id)
                   WHERE a.id IS NOT NULL OR (j.status='filtered' AND lower(j.title) LIKE '%intern%')
                   ORDER BY a.score DESC, j.company, j.title""")
    jobs = []
    for r in rows:
        if r["score"] is None and not (INTERN.search(r["title"] or "") and INDIA.search(r["location"] or "")):
            continue
        jobs.append({**dict(r), "body": json.loads(r["body_json"] or "{}"), "tab": tab_for(r["eligibility"], r["event"])})
    return jobs


def _score(job: dict) -> str:
    return "–" if job["score"] is None else f'{job["score"]:.0f}'


def verdict(job: dict) -> tuple[str, str, str]:
    gates = job["body"].get("gates", [])
    if job["eligibility"] is None:
        return "warn", "Not assessed", "The quick filter set this one aside, so no eligibility checks were run."
    if job["eligibility"] == "ineligible":
        reasons = [str(g.get("reason", "")) for g in gates if g.get("status") == "ineligible"]
        return "bad", "Not eligible", "; ".join(reasons) or "A requirement rules this one out."
    unsure = [GATES.get(g.get("gate"), str(g.get("gate"))).lower() for g in gates if g.get("status") == "unknown"]
    if job["eligibility"] == "eligible" and not unsure:
        return "ok", "Passes every check", "Read the listing once, then apply."
    return "warn", "Check before applying", ("Not clear from the listing: " + ", ".join(unsure) + "."
                                            if unsure else "Some requirements could not be confirmed.")


def _place(location: str) -> str:
    text = location.lower()
    if "remote" in text:
        return "remote"
    return "bengaluru" if "bengaluru" in text or "bangalore" in text else "other"


def _row(job: dict) -> str:
    tone, label, _ = verdict(job)
    search = f'{job["title"] or ""} {job["company"] or ""} {job["location"] or ""}'.lower()
    return (f'<button type="button" class="row" data-id="{escape(job["job_id"])}" data-tab="{job["tab"]}" '
            f'data-where="{_place(job["location"] or "")}" data-search="{escape(search)}">'
            f'<span class="num">{_score(job)}</span><span class="txt"><strong>{escape(job["title"] or "")}</strong>'
            f'<span class="mute">{escape(job["company"] or "")} · {escape(job["location"] or "")}</span></span>'
            f'<span class="dot {tone}" role="img" aria-label="{label}" title="{label}"></span></button>')


def _button(job: dict, event: str, label: str, token: str) -> str:
    if not token:  # a static page has nowhere to save to
        return ""
    return (f'<form method="post" action="/mark"><input type="hidden" name="token" value="{token}">'
            f'<input type="hidden" name="job_id" value="{escape(job["job_id"])}">'
            f'<input type="hidden" name="tab" value="{job["tab"]}">'
            f'<button class="btn" name="event" value="{event}">{label}</button></form>')


def _detail(job: dict, token: str) -> str:
    body = job["body"]
    why = body.get("rationale") or {}
    tone, headline, reason = verdict(job)
    url = job.get("url") or ""
    actions = (f'<a class="btn main" href="{escape(url)}" target="_blank" rel="noopener noreferrer">Open listing ↗</a>'
               if url.startswith(("https://", "http://")) else "")
    if job["tab"] != "shortlist" and job["tab"] != "applied":
        actions += _button(job, "shortlisted", "Shortlist", token)
    if job["tab"] != "applied":
        actions += _button(job, "applied", "Mark as applied", token)
    if job["tab"] != "out":
        actions += _button(job, "skip", "Hide", token)
    if job.get("event") and job["event"] != "reset":
        actions += _button(job, "reset", "Undo status", token)
    checks = ""
    for g in body.get("gates", []):
        cls, mark = MARKS.get(g.get("status"), ("warn", "?"))
        checks += (f'<div class="check"><span class="{cls}">{mark}</span>'
                   f'<strong>{escape(GATES.get(g.get("gate"), str(g.get("gate"))))}</strong>'
                   f'<span class="mute">{escape(str(g.get("reason", "")))}</span></div>')
    bars = ""
    for key, value in (body.get("subscores") or {}).items():
        pct = round(max(0.0, min(1.0, float(value))) * 100)
        name = escape(SCORES.get(key, key))
        bars += (f'<div class="bar"><span>{name}</span><progress max="100" value="{pct}" aria-label="{name}"></progress>'
                 f'<span>{pct}%</span></div>')
    out = (f'<article id="job-{escape(job["job_id"])}" hidden><h2>{escape(job["title"] or "")}</h2>'
           f'<div class="mute">{escape(job["company"] or "")} · {escape(job["location"] or "")} {"" if job["score"] is None else f" · score {_score(job)}/100"}</div>'
           f'<div class="verdict {tone}"><strong class="{tone}">{headline}</strong><div>{escape(reason)}</div></div>'
           f'<div class="actions">{actions}</div>')
    if checks:
        out += f'<h3>Eligibility checks</h3><div class="card">{checks}</div>'
    if bars:
        out += f'<h3>Score breakdown</h3><div class="card">{bars}</div>'
    if body.get("missing"):
        out += f'<h3>Skills not in your profile</h3><div>{escape(", ".join(map(str, body["missing"])))}</div>'
    if why.get("why_apply"):
        out += f'<h3>AI summary · verify against the listing</h3><div>{escape(str(why["why_apply"]))}</div>'
    if why.get("next_action"):
        out += f'<h3>Suggested next step</h3><div>{escape(str(why["next_action"]))}</div>'
    return out + "</article>"


def render(db: DB, token: str = "", note: str = "Know whether an internship is worth applying to") -> str:
    jobs = load_jobs(db)
    total = db.q("SELECT COUNT(*) c FROM jobs")[0]["c"]
    tabs = "".join(f'<button type="button" role="tab" data-tab="{key}" data-empty="{escape(EMPTY[key])}">{label}'
                   f'<b>{sum(j["tab"] == key for j in jobs)}</b></button>' for key, label in TABS.items())
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8"><title>internagent</title>'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<style>{STYLE}</style></head><body><header><div class="top"><h1>internagent</h1>'
            f'<span class="mute">{escape(note)}</span>'
            f'<span class="mute count">{total:,} listings seen · {sum(j["score"] is not None for j in jobs):,} assessed</span></div>'
            f'<nav role="tablist">{tabs}</nav></header><main><aside><div class="filters">'
            '<input id="q" type="search" placeholder="Search role or company" aria-label="Search role or company">'
            '<select id="where" aria-label="Location"><option value="">Anywhere</option><option value="bengaluru">Bengaluru</option>'
            '<option value="remote">Remote</option><option value="other">Elsewhere</option></select></div>'
            f'<div class="list">{"".join(map(_row, jobs))}<div class="empty" id="empty" hidden></div></div></aside>'
            f'<section>{"".join(_detail(j, token) for j in jobs)}<div class="empty" id="none">Select a job to see why it scored that way.</div>'
            f'</section></main><script>{SCRIPT}</script></body></html>')


def make_server(db_path, port: int = 8765) -> ThreadingHTTPServer:
    token = secrets.token_urlsafe(24)

    class Handler(BaseHTTPRequestHandler):
        def _local(self) -> bool:
            return (self.headers.get("Host") or "").split(":")[0] in ("localhost", "127.0.0.1")

        def do_GET(self):
            if not self._local() or self.path.split("?")[0] != "/":
                self.send_error(404)
                return
            db = DB(db_path)
            try:
                page = render(db, token).encode()
            finally:
                db.conn.close()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def do_POST(self):
            if not self._local() or self.path != "/mark":
                self.send_error(404)
                return
            size = min(int(self.headers.get("Content-Length") or 0), 4096)
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(size).decode()).items()}
            if not secrets.compare_digest(form.get("token", "").encode(), token.encode()):
                self.send_error(403)
                return
            db = DB(db_path)
            try:
                rows = db.q("SELECT job_id FROM jobs WHERE job_id=?", [form.get("job_id", "")])
                if not rows or form.get("event") not in EVENTS:
                    self.send_error(400)
                    return
                db.add_event(rows[0]["job_id"], form["event"], "dashboard")
            finally:
                db.conn.close()
            tab = form.get("tab") if form.get("tab") in TABS else "inbox"
            self.send_response(303)
            self.send_header("Location", f"/#tab={tab}")
            self.send_header("Content-Length", "0")
            self.end_headers()

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def serve(db_path, port: int = 8765) -> None:
    server = make_server(db_path, port)
    print(f"internagent dashboard: http://localhost:{port}  (Ctrl+C to stop)")
    server.serve_forever()
