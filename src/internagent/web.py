"""A small local dashboard over the agent's database. Read-only: it never fetches, writes or applies."""
from __future__ import annotations

import json
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .db import DB

GATE_NAMES = {"grad_year": "Graduation year", "degree": "Degree", "location": "Location",
              "deadline": "Deadline", "type": "Job type"}
GATE_MARKS = {"eligible": ("ok", "✓"), "unknown": ("unsure", "?"), "ineligible": ("no", "✕")}

STYLE = """
:root{--bg:#fff7fa;--card:#fff;--ink:#2b1b2e;--mute:#7a6478;--line:#f0dce6;--accent:#c2357a;
--ok:#1f7a4d;--unsure:#9a6700;--no:#b3261e}
@media(prefers-color-scheme:dark){:root{--bg:#171017;--card:#221822;--ink:#f6eaf2;--mute:#bda5ba;
--line:#3b2a39;--accent:#ff86bd;--ok:#6fd3a0;--unsure:#f0c05a;--no:#ff8a80}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
main{max-width:860px;margin:0 auto;padding:40px 20px 80px}h1{margin:0;font-size:32px;letter-spacing:-.02em}
.sub,.mute{color:var(--mute)}.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:24px 0}
.stat,.job{background:var(--card);border:1px solid var(--line);border-radius:16px}
.stat{padding:14px 16px}.stat b{display:block;font-size:26px;color:var(--accent)}
nav{display:flex;gap:8px;margin-bottom:16px;flex-wrap:wrap}nav a{padding:6px 14px;border-radius:99px;
border:1px solid var(--line);color:var(--ink);text-decoration:none}nav a.on{background:var(--accent);
border-color:var(--accent);color:var(--bg)}
.job{margin-bottom:12px;padding:0 18px}summary{display:flex;gap:16px;align-items:center;padding:16px 0;cursor:pointer;list-style:none}
.score{font-size:24px;font-weight:700;min-width:42px;text-align:center;color:var(--accent)}
.title{flex:1;min-width:0}.title b{display:block}.pill{font-size:12px;padding:3px 10px;border-radius:99px;border:1px solid currentColor;white-space:nowrap}
.ok{color:var(--ok)}.unsure{color:var(--unsure)}.no{color:var(--no)}
.body{border-top:1px solid var(--line);padding:14px 0 18px}ul{list-style:none;padding:0;margin:0 0 12px}li{padding:3px 0}
a{color:var(--accent)}h3{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--mute);margin:14px 0 4px}
"""


def load_jobs(db: DB) -> list[dict]:
    rows = db.q("""SELECT j.company, j.title, j.location, j.canonical_url url, a.score, a.priority, a.eligibility, a.body_json
                   FROM jobs j JOIN assessments a ON a.id = (SELECT MAX(id) FROM assessments WHERE job_id=j.job_id)
                   ORDER BY a.score DESC""")
    return [{**dict(r), "body": json.loads(r["body_json"] or "{}")} for r in rows]


def _card(job: dict) -> str:
    body = job["body"]
    why = body.get("rationale") or {}
    tone = {"eligible": "ok", "unknown": "unsure", "ineligible": "no"}.get(job["eligibility"], "unsure")
    label = {"ok": "Eligible", "unsure": "Check eligibility", "no": "Not eligible"}[tone]
    gates = ""
    for g in body.get("gates", []):
        cls, mark = GATE_MARKS.get(g.get("status"), ("unsure", "?"))
        gates += (f'<li><span class="{cls}">{mark}</span> <b>{escape(GATE_NAMES.get(g.get("gate"), str(g.get("gate"))))}</b>'
                  f' <span class="mute">{escape(str(g.get("reason", "")))}</span></li>')
    extra = ""
    if body.get("missing"):
        extra += f'<h3>Skills not in your profile</h3><div>{escape(", ".join(map(str, body["missing"])))}</div>'
    if why.get("why_apply"):
        extra += f'<h3>AI summary (check it against the listing)</h3><div>{escape(str(why["why_apply"]))}</div>'
    if why.get("next_action"):
        extra += f'<h3>Next step</h3><div>{escape(str(why["next_action"]))}</div>'
    url = job.get("url") or ""
    link = (f'<p><a href="{escape(url)}" target="_blank" rel="noopener noreferrer">Open the listing ↗</a></p>'
            if url.startswith(("https://", "http://")) else "")
    return (f'<details class="job"><summary><span class="score">{job["score"]:.0f}</span><span class="title">'
            f'<b>{escape(job["title"] or "")}</b><span class="mute">{escape(job["company"] or "")} · {escape(job["location"] or "")}</span>'
            f'</span><span class="pill {tone}">{label}</span></summary>'
            f'<div class="body"><ul>{gates}</ul>{extra}{link}</div></details>')


def render(db: DB, show_all: bool = False) -> str:
    jobs = load_jobs(db)
    open_jobs = [j for j in jobs if j["eligibility"] != "ineligible"]
    shown = jobs if show_all else open_jobs
    total = db.q("SELECT COUNT(*) c FROM jobs")[0]["c"]
    stats = "".join(f'<div class="stat"><b>{n:,}</b>{text}</div>' for n, text in
                    ((total, "listings seen"), (len(jobs), "fully assessed"), (len(open_jobs), "not ruled out")))
    cards = "".join(map(_card, shown)) or '<p class="mute">Nothing here yet. Run <code>agent run</code>.</p>'
    tabs = (f'<a href="/" class="{"" if show_all else "on"}">Worth a look</a>'
            f'<a href="/?all=1" class="{"on" if show_all else ""}">Everything assessed</a>')
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8"><title>internagent</title>'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<style>{STYLE}</style></head><body><main><h1>internagent</h1>'
            '<div class="sub">Finds internships and explains why each one is or is not worth applying to. '
            'It never applies for you.</div>'
            f'<div class="stats">{stats}</div><nav>{tabs}</nav>{cards}</main></body></html>')


def serve(db_path, port: int = 8765) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            host = (self.headers.get("Host") or "").split(":")[0]
            path, _, query = self.path.partition("?")
            if host not in ("localhost", "127.0.0.1") or path != "/":
                self.send_error(404)
                return
            db = DB(db_path)
            try:
                page = render(db, show_all="all=1" in query).encode()
            finally:
                db.conn.close()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

    print(f"internagent dashboard: http://localhost:{port}  (Ctrl+C to stop)")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
