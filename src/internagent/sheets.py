"""Google Sheets sync. Your columns are never reordered, renamed, deleted or overwritten.

- user_owned columns: read only (status edits flow back into SQLite as events)
- system columns: written by the agent; missing ones are appended after your last column
- rows are matched on `key_column` (Agent Job ID); unmatched rows you created are left untouched
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from .db import DB
from .models import JobPosting


def open_ws(settings: dict[str, Any]):
    import gspread
    from .config import expand
    s = settings["sheets"]
    gc = gspread.service_account(filename=str(expand(s["service_account_file"])))
    sh = gc.open_by_key(s["spreadsheet_id"])
    return sh, sh.worksheet(s.get("worksheet", "Sheet1"))


def inspect(ws) -> dict[str, Any]:
    values = ws.get_all_values()
    header = values[0] if values else []
    return {"header": header, "rows": len(values) - 1 if values else 0, "sample": values[1:4]}


def row_for(db: DB, job: Any) -> dict[str, str]:
    a = db.latest_assessment(job["job_id"]) or {}
    p = JobPosting.model_validate_json(job["posting_json"]) if job["posting_json"] else None
    r = a.get("rationale") or {}
    st = p.stipend if p else None
    stipend = ""
    if st:
        stipend = "Unpaid" if st.unpaid else (f"₹{st.max_inr_month or st.min_inr_month:,}/mo" if (st.max_inr_month or st.min_inr_month) else "")
    return {
        "company": job["company"] or (p.company if p else ""),
        "title": job["title"] or (p.title if p else ""),
        "location": ", ".join(p.locations) if p and p.locations else (job["location"] or ""),
        "stipend": stipend or (job["stipend_text"] or ""),
        "deadline": (p.deadline if p else "") or "",
        "url": job["canonical_url"] or "",
        "source": job["source"] or "",
        "score": f"{a['score']:.0f}" if a else "",
        "priority": a.get("priority", "Needs JD" if job["status"] == "needs_jd" else ""),
        "eligibility": a.get("eligibility", ""),
        "strengths": "; ".join(r.get("strengths", [])),
        "gaps": "; ".join(r.get("gaps", []) or a.get("missing", [])),
        "red_flags": "; ".join(r.get("red_flags", [])),
        "why_apply": r.get("why_apply", ""),
        "resume": a.get("resume_id") or "",
        "next_action": r.get("next_action", "Paste the JD: agent add-jd " + job["job_id"] if job["status"] == "needs_jd" else ""),
        "first_seen": (job["first_seen"] or "")[:10],
    }


def plan_sync(header: list[str], rows: list[list[str]], smap: dict[str, Any], jobs: list[dict[str, str]]) -> dict[str, Any]:
    """Pure function: compute header additions, cell updates, appends and pulled statuses. Unit-tested."""
    key_col = smap["key_column"]
    sys_cols = dict(smap["system"])
    user_cols = dict(smap.get("user_owned", {}))
    new_header = list(header)
    added = [c for c in [key_col, *sys_cols.values()] if c not in new_header]
    new_header += added
    idx = {h: i for i, h in enumerate(new_header)}
    key_i = idx[key_col]
    by_key = {}
    for r_i, row in enumerate(rows):
        if len(row) > key_i and row[key_i]:
            by_key[row[key_i]] = (r_i, row)

    updates: list[tuple[int, int, str]] = []   # (row_index_0based_in_rows, col_index, value)
    appends: list[list[str]] = []
    pulled: dict[str, dict[str, str]] = {}
    for j in jobs:
        jid = j["job_id"]
        if jid in by_key:
            r_i, row = by_key[jid]
            for field, col in sys_cols.items():
                v = j.get(field, "")
                c = idx[col]
                cur = row[c] if c < len(row) else ""
                if cur != v:
                    updates.append((r_i, c, v))
            pulled[jid] = {f: (row[idx[c]] if c in idx and idx[c] < len(row) else "") for f, c in user_cols.items()}
        else:
            new_row = [""] * len(new_header)
            new_row[key_i] = jid
            for field, col in sys_cols.items():
                new_row[idx[col]] = j.get(field, "")
            appends.append(new_row)
    return {"header": new_header, "added_columns": added, "updates": updates, "appends": appends, "pulled": pulled}


def sync(db: DB, settings: dict[str, Any], smap: dict[str, Any], dry_run: bool = True, min_status: tuple = ("assessed", "needs_jd")) -> dict[str, Any]:
    import gspread
    sh, ws = open_ws(settings)
    values = ws.get_all_values()
    header, rows = (values[0], values[1:]) if values else ([], [])
    jobs = []
    for job in db.q(f"SELECT * FROM jobs WHERE status IN ({','.join('?' * len(min_status))})", list(min_status)):
        d = row_for(db, job)
        d["job_id"] = job["job_id"]
        jobs.append(d)
    plan = plan_sync(header, rows, smap, jobs)
    summary = {"added_columns": plan["added_columns"], "cell_updates": len(plan["updates"]), "appends": len(plan["appends"]),
               "pulled": len(plan["pulled"])}
    if dry_run:
        summary["preview_updates"] = plan["updates"][:10]
        return summary

    # Backup copy of the whole spreadsheet before the first real write each day
    if not db.q("SELECT 1 FROM runs WHERE stage='sheet_backup' AND substr(started,1,10)=date('now')"):
        sh.client.copy(sh.id, title=f"{sh.title} backup (internagent)", copy_permissions=False)
        db.log_run("sheet_backup", True)

    if plan["added_columns"]:
        if ws.col_count < len(plan["header"]):
            ws.add_cols(len(plan["header"]) - ws.col_count)
        ws.update([plan["header"]], "A1")
    cells = [gspread.Cell(row=r + 2, col=c + 1, value=v) for r, c, v in plan["updates"]]
    if cells:
        ws.update_cells(cells, value_input_option="RAW")
    if plan["appends"]:
        ws.append_rows(plan["appends"], value_input_option="RAW")

    # Pull your status edits back as application events
    status_col = smap.get("user_owned", {}).get("status")
    for jid, vals in plan["pulled"].items():
        st = (vals.get("status") or "").strip()
        prev = db.q("SELECT last_status FROM sheet_sync WHERE job_id=?", [jid])
        if st and (not prev or prev[0]["last_status"] != st):
            db.add_event(jid, st.lower(), note="from sheet")
        db.x("INSERT OR REPLACE INTO sheet_sync (job_id, last_pushed_hash, last_status) VALUES (?,?,?)",
             [jid, hashlib.sha1(json.dumps(vals, sort_keys=True).encode()).hexdigest()[:10], st])
    db.log_run("sheet_sync", True)
    return summary
