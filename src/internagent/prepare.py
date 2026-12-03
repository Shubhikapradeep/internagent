"""P4 cover letter + P5 verification. A draft with any unsupported claim cannot be approved."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .db import DB, now
from .llm import LLM
from .models import Draft, JobPosting, VerifyResult

P4 = """Write a cover letter for an internship application as a list of sentences.
Hard rules:
- Every sentence that says anything about the candidate (skills, experience, results, traits) is kind='claim' and MUST list
  the evidence ids it relies on, chosen ONLY from EVIDENCE. If no evidence supports a point, do not make it.
- Greetings, closings, and sentences only about the company/role are kind='generic' with no evidence ids.
- Do not invent numbers, employers, awards, or tools. Use only what EVIDENCE summaries state.
- 180-250 words total. Structure: hook tied to the company's work -> two evidence-backed matches -> why this role -> availability.
Follow STYLE."""

P5 = """You verify claims in a cover letter. For each CLAIM, decide if the cited EVIDENCE summaries fully support it.
Unsupported = adds facts, numbers, tools, scope or outcomes that the evidence does not state. Be strict."""


def _evidence_pool(assessment: dict, profile: dict[str, Any]) -> dict[str, dict]:
    ev = {e["id"]: e for e in profile.get("evidence", [])}
    ids = {i for m in assessment.get("matches", []) for i in m.get("evidence_ids", []) if m.get("tier")}
    res = next((r for r in profile.get("resumes", []) if r["id"] == assessment.get("resume_id")), None)
    if res:
        ids |= set(res.get("featured", []))
    return {i: ev[i] for i in sorted(ids) if i in ev}


def cover_letter(llm: LLM, db: DB, job_id: str, profile: dict[str, Any], out_dir: Path) -> tuple[Path, bool]:
    job = db.job(job_id)
    if job is None:
        raise KeyError(job_id)
    a = db.latest_assessment(job["job_id"])
    if not a:
        raise RuntimeError("Assess the job first (agent run).")
    posting = JobPosting.model_validate_json(job["posting_json"])
    pool = _evidence_pool(a, profile)
    user = json.dumps({
        "JOB": {"title": posting.title, "company": posting.company, "summary": posting.summary},
        "EVIDENCE": [{"id": k, "artifact": v["artifact"], "summary": v["summary"]} for k, v in pool.items()],
        "CANDIDATE": {"name": profile["name"], "degree": profile["degree"], "university": profile["university"],
                      "grad_year": profile["grad_year"], "availability": profile.get("availability", "")},
        "STYLE": profile.get("style_guide", ""),
    }, indent=1)
    draft = llm.structured("cover_letter", llm.mid, P4, user, Draft)

    problems: list[str] = []
    for i, s in enumerate(draft.sentences):
        if s.kind == "claim" and (not s.evidence_ids or not set(s.evidence_ids) <= set(pool)):
            problems.append(f"#{i}: claim without valid evidence ids -> {s.text}")
    claims = [(i, s) for i, s in enumerate(draft.sentences) if s.kind == "claim" and s.evidence_ids and set(s.evidence_ids) <= set(pool)]
    if claims:
        vr = llm.structured("verify", llm.small, P5, json.dumps({
            "CLAIMS": [{"index": i, "text": s.text, "evidence": [pool[e]["summary"] for e in s.evidence_ids]} for i, s in claims]
        }, indent=1), VerifyResult)
        for it in vr.items:
            if not it.supported:
                problems.append(f"#{it.index}: unsupported -> {it.reason}")

    ok = not problems
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{job['job_id']}_cover_letter.md"
    body = " ".join(s.text for s in draft.sentences)
    header = f"<!-- job {job['job_id']} | {posting.company} | {posting.title} | verified={ok} -->\n"
    notes = "" if ok else "\n\n---\nBLOCKED - fix or remove these sentences before approving:\n" + "\n".join(f"- {p}" for p in problems)
    path.write_text(header + body + notes + "\n")
    db.x("INSERT OR REPLACE INTO documents (doc_id, job_id, kind, path, status, created_at, verify_json) VALUES (?,?,?,?,?,?,?)",
         [f"{job['job_id']}:cover", job["job_id"], "cover_letter", str(path), "draft" if ok else "blocked", now(), json.dumps(problems)])
    return path, ok


EXPORT_RULES = """1. Every sentence that says anything about me (skills, experience, results, traits) must end with citation tags such as [E1] or [E2][E5], using ONLY ids listed under EVIDENCE.
2. Use only what the EVIDENCE summaries state. Do not invent numbers, employers, awards, tools, team sizes or outcomes.
3. Respect the tier. 'demonstrated' = I shipped or did it. 'coursework' = I studied or built it in a course or an unfinished project. 'listed' = I have only touched it. Never describe coursework or listed items as production experience.
4. If a point has no evidence, leave it out and name it under "Gaps I did not cover" after the letter. Do not fill the gap with a plausible claim.
5. Greetings, closings and sentences only about the company or role carry no tag.
6. Length 180-250 words. Structure: hook tied to the company's work -> two evidence-backed matches -> why this role -> availability.
7. After the letter, print a table: sentence number | evidence ids | the part of the evidence summary that supports it."""


def export_prompt(db: DB, job_id: str, profile: dict[str, Any], out_dir: Path) -> Path:
    """Write one self-contained prompt file to paste into a Claude chat. No LLM call, no network, no cost."""
    job = db.job(job_id)
    if job is None:
        raise KeyError(job_id)
    a = db.latest_assessment(job["job_id"])
    if not a or not job["posting_json"]:
        raise RuntimeError("Assess the job first (agent run, or agent add-jd).")
    posting = JobPosting.model_validate_json(job["posting_json"])
    pool = _evidence_pool(a, profile) or {e["id"]: e for e in profile.get("evidence", [])}

    skills = [f"- {r.value} ({'required' if r.required else 'nice to have'})" for r in posting.requirements if r.kind == "skill"]
    st = posting.stipend
    stipend = "unpaid" if st.unpaid else (f"INR {st.min_inr_month}-{st.max_inr_month}/month" if st.max_inr_month else "not stated")
    gates = [f"- {g['gate']}: {g['status']} ({g['reason']})" for g in a.get("gates", [])]
    evidence = [f"- [{k}] ({v['tier']}) {v['artifact']}: {v['summary']}" for k, v in pool.items()]

    text = f"""# Task: write a cover letter I will review and send myself

Write the cover letter for the role below. Follow RULES exactly. I will check every cited claim against my own records.

## RULES
{EXPORT_RULES}

## CANDIDATE
{profile['name']} | {profile['degree']} | {profile['university']} | graduating {profile['grad_year']}
Availability: {profile.get('availability', '')}

## ROLE
{posting.title} at {posting.company}
Location: {', '.join(posting.locations) or 'not stated'} | Work mode: {posting.work_mode} | Stipend: {stipend} | Duration (months): {posting.duration_months or 'not stated'}
What the intern does: {posting.summary or '(see description excerpt)'}
Skills asked for:
{chr(10).join(skills) or '- (none extracted)'}
Eligibility checks (from my tool, verify before applying):
{chr(10).join(gates)}

## EVIDENCE (the only facts about me you may use)
{chr(10).join(evidence)}

## STYLE
{profile.get('style_guide', '').strip()}

## JOB DESCRIPTION EXCERPT
{(job['jd_text'] or '')[:6000]}
"""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{job['job_id']}_prompt.md"
    path.write_text(text)
    return path
